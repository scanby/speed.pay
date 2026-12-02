from __future__ import annotations

import argparse
import asyncio
import os
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path

if sys.platform == "win32" and hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import socketio
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.infrastructure.config import detect_lan_ip, logger, settings
from app.infrastructure.database import SessionLocal, init_database
from app.infrastructure.device_registry import device_registry
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from app.infrastructure.socketio_manager import socket_manager
from app.infrastructure.updater_service import (
    UnattendedUpdaterService,
    get_installed_version,
)
from app.presentation.routes import admin_routes, auth_routes, deposit_routes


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
    logger.info(
        "NequiPay POS Central v%s iniciado | Local: http://127.0.0.1:%s/pos/ | LAN: http://%s:%s/pos/ (Modo WAL activo)",
        get_installed_version(),
        settings.SERVER_PORT,
        lan_ip,
        settings.SERVER_PORT,
    )
    yield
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
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

fastapi_app.include_router(auth_routes.router)
fastapi_app.include_router(deposit_routes.router)
fastapi_app.include_router(deposit_routes.devices_router)
fastapi_app.include_router(admin_routes.router)

Path(settings.AUDIO_DIR).mkdir(parents=True, exist_ok=True)
fastapi_app.mount("/static/audio", StaticFiles(directory=settings.AUDIO_DIR), name="audio")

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
        "app_version": get_installed_version(),
        "lan_ip": detect_lan_ip(),
        "active_pos_clients": socket_manager.get_active_client_count(),
        "android_status": summary["state"],
        "android_listening_count": summary["listening_count"],
        "github_repo": github_repo,
    }


@fastapi_app.get("/")
def root_redirect():
    if CLIENT_WEB_DIR.exists():
        return RedirectResponse(url="/pos/", status_code=307)
    return {"service": settings.APP_NAME, "status": "running"}


# Monta Socket.IO envolviendo FastAPI en ASGI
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
        try:
            from app.presentation.server_gui import ServerControlGui

            srv_config = _build_uvicorn_config(
                port=configured_port or settings.SERVER_PORT,
                use_default_logs=False,
            )
            uvicorn_server = _BackgroundUvicornServer(srv_config)

            def _run_api_server() -> None:
                try:
                    uvicorn_server.run()
                except Exception as exc:
                    logger.critical(
                        "Error fatal al iniciar el servidor en el puerto %s: %s",
                        configured_port,
                        exc,
                    )

            api_thread = threading.Thread(target=_run_api_server, daemon=True)
            api_thread.start()

            def _stop_api_server() -> None:
                uvicorn_server.should_exit = True

            gui = ServerControlGui(
                start_minimized=args.minimized,
                on_shutdown=_stop_api_server,
            )
            gui.run()
        except Exception as exc:
            logger.warning("No fue posible iniciar la interfaz gráfica (%s). Pasando a modo consola.", exc)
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
