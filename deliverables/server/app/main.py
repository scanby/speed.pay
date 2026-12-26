from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import socketio
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

# Permite arrancar también con `python app/main.py`
_SERVER_ROOT = str(Path(__file__).resolve().parent.parent)
if _SERVER_ROOT not in sys.path:
    sys.path.insert(0, _SERVER_ROOT)

from app.application.dtos import DepositIngestIn
from app.application.use_cases import DepositUseCases
from app.domain.entities import DepositSource, ServerSettings
from app.domain.exceptions import DuplicateTransactionError, ForbiddenError
from app.domain.repositories import ITtsService
from app.infrastructure.config import detect_lan_ip, logger, settings
from app.infrastructure.database import SessionLocal, init_database
from app.infrastructure.device_registry import device_registry
from app.infrastructure.email_listener import EmailImapService, MailboxRead, email_runtime_tracker
from app.infrastructure.repositories_impl import (
    SqlAlchemyAccountRepository,
    SqlAlchemyAuditRepository,
    SqlAlchemyConfigRepository,
    SqlAlchemyTransactionRepository,
)
from app.infrastructure.socketio_manager import socket_manager
from app.infrastructure.updater_service import (
    UnattendedUpdaterService,
    get_installed_version,
)
from app.presentation.dependencies import _tts_singleton
from app.presentation.routes import admin_routes, audio_routes, auth_routes, deposit_routes, pos_routes
from app.presentation.socket_auth import (
    authorize_pos_client,
    authorize_pos_client_context,
    is_socket_auth_still_valid,
)


async def _unattended_auto_update_loop() -> None:
    """Revisa periódicamente cada 6 horas si hay una versión superior y actualiza desatendidamente."""
    updater = UnattendedUpdaterService()
    while True:
        await asyncio.sleep(60)  # Espera inicial tras arranque
        try:
            with SessionLocal() as db:
                cfg = SqlAlchemyConfigRepository(db).get_settings()
            if cfg.auto_update_enabled and getattr(sys, "frozen", False):
                check = await updater.check_for_updates(cfg.github_repo)
                if check.update_available and check.server_download_url:
                    logger.info(
                        "Actualización automática desatendida detectada: v%s -> v%s",
                        check.current_version,
                        check.latest_version,
                    )
                    await updater.download_and_schedule_unattended_install(
                        check.server_download_url,
                        check.sha256_sums_url,
                    )
                    await asyncio.sleep(1.0)
                    os._exit(0)
        except Exception as exc:
            logger.warning("Fallo en ciclo de auto-actualización: %s", exc)
        await asyncio.sleep(6 * 3600)


def _advance_email_cursor(cfg: ServerSettings, new_uid: int, uidvalidity: str) -> ServerSettings:
    """Guarda el avance. Si entretanto se cambió de buzón, detiene el lote sin tocar el cursor nuevo."""
    if (new_uid, uidvalidity) == (cfg.email_last_uid, cfg.email_uidvalidity):
        return cfg
    with SessionLocal() as db:
        if not SqlAlchemyConfigRepository(db).advance_email_cursor(cfg, new_uid, uidvalidity):
            raise RuntimeError("La configuración del correo cambió durante la lectura; se reiniciará.")
    return replace(cfg, email_last_uid=new_uid, email_uidvalidity=uidvalidity)


async def _ingest_email_batch(cfg: ServerSettings, read: MailboxRead, tts_service: ITtsService) -> ServerSettings:
    """
    Registra los pagos del lote y confirma cada correo solo cuando su resultado quedó guardado.
    Ante un fallo inesperado se detiene sin avanzar: el siguiente ciclo repite ese correo.
    """
    for item in read.items:
        try:
            payload = DepositIngestIn(
                account_alias=cfg.email_account_alias or "Caja Principal",
                sender_name=item["sender_name"],
                amount_cop=item["amount_cop"],
                raw_notification=item["raw_notification"],
                captured_at=item["captured_at"],
                source=DepositSource.EMAIL_IMAP,
                provider=item.get("provider", "NEQUI"),
            )
            with SessionLocal() as db:
                uc = DepositUseCases(
                    tx_repo=SqlAlchemyTransactionRepository(db),
                    account_repo=SqlAlchemyAccountRepository(db),
                    config_repo=SqlAlchemyConfigRepository(db),
                    tts_service=tts_service,
                    ws_manager=socket_manager,
                    audit_repo=SqlAlchemyAuditRepository(db),
                )
                await uc.ingest_deposit(payload, client_ip="EMAIL_IMAP")
            email_runtime_tracker.increment_captured()
            logger.info("Pago capturado vía correo IMAP: $%s de %s", item["amount_cop"], item["sender_name"])
        except DuplicateTransactionError:
            email_runtime_tracker.increment_dedup()
            logger.info("Correo IMAP de un pago ya capturado por otro canal: $%s", item["amount_cop"])
        except (ValidationError, ForbiddenError) as exc:
            # Repetirlo daría el mismo resultado: se deja constancia y se sigue
            logger.error("Correo de pago no registrado (UID=%s, $%s): %s", item["uid"], item["amount_cop"], exc)
            email_runtime_tracker.report_problem(
                f"Un correo de pago por ${item['amount_cop']} no se registró (UID {item['uid']}); revísalo a mano."
            )
        cfg = _advance_email_cursor(cfg, item["uid"], read.uidvalidity)
    return _advance_email_cursor(cfg, read.last_uid, read.uidvalidity)


_IDLE_SECONDS = 300
_shutting_down = threading.Event()


async def _wait_for_mail(cfg: ServerSettings) -> bool:
    """Espera correo nuevo en tiempo real. False si hay que seguir consultando cada cierto tiempo."""

    def same_mailbox() -> bool:
        if _shutting_down.is_set():
            return False
        with SessionLocal() as db:
            now = SqlAlchemyConfigRepository(db).get_settings()
        return now.email_enabled and (now.email_imap_host, now.email_username, now.email_folder, now.email_password) == (
            cfg.email_imap_host, cfg.email_username, cfg.email_folder, cfg.email_password
        )

    try:
        return await asyncio.to_thread(EmailImapService.wait_for_mail, cfg, _IDLE_SECONDS, same_mailbox)
    except Exception as exc:
        logger.info("Espera IMAP IDLE interrumpida (%s); se consulta por intervalos.", exc)
        return False


async def _prewarm_voice() -> None:
    """Genera por adelantado los montos frecuentes, si el servicio de voz lo admite."""
    prewarm = getattr(_tts_singleton, "prewarm_common_amounts", None)
    if prewarm is None:
        return
    try:
        with SessionLocal() as db:
            cfg = SqlAlchemyConfigRepository(db).get_settings()
        if cfg.tts_enabled:
            await prewarm(cfg.tts_voice)
    except Exception as exc:
        logger.warning("No se pudieron preparar los audios frecuentes: %s", exc)


async def _email_imap_poll_loop() -> None:
    """Monitorea en segundo plano el correo IMAP configurado y envía depósitos al flujo único deduplicado."""
    await asyncio.sleep(5)
    while True:
        poll_seconds = 15
        try:
            with SessionLocal() as db:
                cfg_repo = SqlAlchemyConfigRepository(db)
                cfg = cfg_repo.get_settings()

            if not cfg.email_enabled:
                email_runtime_tracker.set_status("disabled", "Canal correo IMAP desactivado (opcional)")
                await asyncio.sleep(10)
                continue

            poll_seconds = max(15, int(cfg.email_poll_seconds or 25))
            if not cfg.email_username or not cfg.email_password:
                email_runtime_tracker.set_status("error", "Falta correo o contraseña de aplicación IMAP")
                await asyncio.sleep(15)
                continue

            read = await asyncio.to_thread(EmailImapService.read_mailbox, cfg)
            cfg = await _ingest_email_batch(cfg, read, _tts_singleton)

            problem = email_runtime_tracker.take_problem()
            if problem:
                email_runtime_tracker.set_status("error", problem)
            else:
                email_runtime_tracker.set_status(
                    "active",
                    f"Monitoreando {cfg.email_username} ({cfg.email_folder})",
                )
                if await _wait_for_mail(cfg):
                    continue
        except Exception as exc:
            logger.warning("Error en lectura IMAP: %s", exc)
            email_runtime_tracker.set_status("error", f"Error IMAP: {exc}")

        await asyncio.sleep(poll_seconds)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    loop = asyncio.get_running_loop()
    default_handler = loop.get_exception_handler()

    def _resilient_loop_exception_handler(ev_loop, context):
        exc = context.get("exception")
        winerr = getattr(exc, "winerror", None)
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)) or winerr in (
            64,
            121,
            995,
            10053,
            10054,
        ):
            logger.debug("Socket cerrado por inactividad/red (WinError %s): %s", winerr, exc)
            return
        if default_handler is not None:
            default_handler(ev_loop, context)
        else:
            ev_loop.default_exception_handler(context)

    loop.set_exception_handler(_resilient_loop_exception_handler)

    init_database()
    with SessionLocal() as db:
        SqlAlchemyConfigRepository(db).get_settings()
    Path(settings.AUDIO_DIR).mkdir(parents=True, exist_ok=True)
    lan_ip = detect_lan_ip()
    bg_task = asyncio.create_task(_unattended_auto_update_loop())
    _shutting_down.clear()
    email_task = asyncio.create_task(_email_imap_poll_loop())
    voice_task = asyncio.create_task(_prewarm_voice())
    logger.info(
        "NequiPay POS Central v%s iniciado | Local: http://127.0.0.1:%s/pos/ | LAN: http://%s:%s/pos/ (Modo WAL activo)",
        get_installed_version(),
        settings.SERVER_PORT,
        lan_ip,
        settings.SERVER_PORT,
    )
    yield
    _shutting_down.set()
    voice_task.cancel()
    email_task.cancel()
    bg_task.cancel()
    logger.info("Deteniendo servidor NequiPay POS...")


fastapi_app = FastAPI(
    title=settings.APP_NAME,
    version=get_installed_version(),
    lifespan=lifespan,
)

fastapi_app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

fastapi_app.include_router(auth_routes.router)
fastapi_app.include_router(deposit_routes.router)
fastapi_app.include_router(deposit_routes.devices_router)
fastapi_app.include_router(admin_routes.router)
fastapi_app.include_router(pos_routes.router)

Path(settings.AUDIO_DIR).mkdir(parents=True, exist_ok=True)
fastapi_app.include_router(audio_routes.router)

# Sirve el Frontend Web POS compatible con Windows 7 (ES5/ES6), tanto en dev como dentro de PyInstaller .exe
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    CLIENT_WEB_DIR = Path(sys._MEIPASS) / "client_win7" / "web_pos"
else:
    CLIENT_WEB_DIR = Path(__file__).resolve().parent.parent.parent / "client_win7" / "web_pos"

if CLIENT_WEB_DIR.exists():
    fastapi_app.mount("/pos", StaticFiles(directory=str(CLIENT_WEB_DIR), html=True), name="pos_web")


@fastapi_app.get("/api/health")
def health_check() -> dict:
    github_repo = ""
    try:
        with SessionLocal() as db:
            github_repo = SqlAlchemyConfigRepository(db).get_settings().github_repo
    except Exception:
        github_repo = ""
    summary = device_registry.summarize_overall()
    return {
        "status": "online",
        "server_time": datetime.now(timezone.utc).isoformat(),
        "app_version": get_installed_version(),
        "lan_ip": detect_lan_ip(),
        "active_pos_clients": socket_manager.get_active_client_count(),
        "android_status": summary["state"],
        "android_listening_count": summary["listening_count"],
        "nequi_health_state": summary["nequi_health_state"],
        "health_warnings": summary["health_warnings"],
        "github_repo": github_repo,
    }


@fastapi_app.get("/")
def root_redirect():
    if CLIENT_WEB_DIR.exists():
        return RedirectResponse(url="/pos/", status_code=307)
    return {"service": settings.APP_NAME, "status": "running"}


# Monta Socket.IO envolviendo FastAPI en ASGI
socket_manager.authorize = authorize_pos_client
socket_manager.authorize_context = authorize_pos_client_context
socket_manager.revalidate_client = is_socket_auth_still_valid
app = socketio.ASGIApp(socket_manager.sio, other_asgi_app=fastapi_app)


class _BackgroundUvicornServer(uvicorn.Server):
    """Evita el registro de señales de sistema cuando Uvicorn corre en hilo secundario tras la GUI."""

    def install_signal_handlers(self) -> None:
        return None


def _build_uvicorn_config(port: int, use_default_logs: bool) -> uvicorn.Config:
    kwargs = {
        "app": app,
        "host": settings.SERVER_HOST,
        "port": port,
        "loop": "asyncio",
        "timeout_keep_alive": 30,
        "ws_ping_interval": 20.0,
        "ws_ping_timeout": 20.0,
        "log_level": "info",
    }
    if not use_default_logs:
        kwargs["log_config"] = None
    return uvicorn.Config(**kwargs)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="NequiPay POS Central Server")
    parser.add_argument("--nogui", action="store_true", help="Ejecutar en modo consola sin interfaz gráfica")
    parser.add_argument("--minimized", action="store_true", help="Iniciar minimizado en la bandeja del sistema")
    args, _ = parser.parse_known_args()

    init_database()
    with SessionLocal() as db:
        configured_port = SqlAlchemyConfigRepository(db).get_settings().server_port

    if args.nogui:
        try:
            uvicorn.run(
                app,
                host=settings.SERVER_HOST,
                port=configured_port or settings.SERVER_PORT,
                loop="asyncio",
                timeout_keep_alive=30,
                ws_ping_interval=20.0,
                ws_ping_timeout=20.0,
                log_level="info",
            )
        except Exception as exc:
            logger.critical("Error fatal al iniciar el servidor en el puerto %s: %s", configured_port, exc)
            raise
    else:
        api_thread = None
        try:
            from app.presentation.server_gui import ServerControlGui

            srv_config = _build_uvicorn_config(
                port=configured_port or settings.SERVER_PORT,
                use_default_logs=False,
            )
            uvicorn_server = _BackgroundUvicornServer(srv_config)

            startup_error: list[str] = []

            def _run_api_server() -> None:
                try:
                    uvicorn_server.run()
                    if not uvicorn_server.started:
                        startup_error.append("no se pudo iniciar")
                except (Exception, SystemExit) as exc:
                    # Uvicorn sale con SystemExit si el puerto está ocupado
                    startup_error.append(f"no se pudo usar el puerto {srv_config.port}")
                    logger.critical(
                        "Error fatal al iniciar el servidor en el puerto %s: %s",
                        configured_port,
                        exc,
                    )

            api_thread = threading.Thread(target=_run_api_server, daemon=True)
            api_thread.start()

            def _stop_api_server() -> None:
                uvicorn_server.should_exit = True

            def _server_status() -> tuple[str, str]:
                if startup_error:
                    return "error", startup_error[0]
                return ("listening" if uvicorn_server.started else "starting"), ""

            gui = ServerControlGui(
                server_status=_server_status,
                listening_port=srv_config.port,
                start_minimized=args.minimized,
                on_shutdown=_stop_api_server,
            )
            gui.run()
        except Exception as exc:
            logger.warning("No fue posible iniciar la interfaz gráfica (%s). Pasando a modo consola.", exc)
            if api_thread is not None:
                # El servidor ya corre en su hilo: abrir otro fallaría por puerto ocupado
                api_thread.join()
            else:
                uvicorn.run(
                    app,
                    host=settings.SERVER_HOST,
                    port=configured_port or settings.SERVER_PORT,
                    loop="asyncio",
                    timeout_keep_alive=30,
                    ws_ping_interval=20.0,
                    ws_ping_timeout=20.0,
                    log_level="info",
                )
