import asyncio
import base64
import csv
import io
import json
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional

import qrcode

from app.application.dtos import (
    AndroidDeviceOut,
    AuthSessionOut,
    CreateCashierIn,
    DailyDepositsOut,
    DepositIngestIn,
    DepositOut,
    DevicesOverviewOut,
    EmailConfigOut,
    EmailTestResultOut,
    LoginIn,
    NequiAccountIn,
    NequiAccountOut,
    PosClientOut,
    QrConfigOut,
    ServerConfigOut,
    SetupAdminIn,
    UpdateCheckOut,
    UpdateConfigIn,
    UpdateEmailConfigIn,
    UpdateInstallOut,
    UserOut,
)
from app.domain.entities import (
    AuditLog,
    DepositTransaction,
    NequiAccount,
    ServerSettings,
    User,
    UserRole,
)
from app.domain.exceptions import (
    DuplicateTransactionError,
    ForbiddenError,
    ResourceNotFoundError,
    SetupAlreadyCompletedError,
    UnauthorizedError,
)
from app.domain.repositories import (
    IAccountRepository,
    IAuditRepository,
    IConfigRepository,
    ITransactionRepository,
    ITtsService,
    IUserRepository,
)
from app.domain.services import (
    build_tts_phrase,
    compute_idempotency_hash,
    find_cross_channel_duplicate,
    monto_a_letras,
    parse_confirmed_channels,
)
from app.infrastructure.config import detect_lan_ip, logger, settings
from app.infrastructure.device_registry import device_registry
from app.infrastructure.email_listener import EmailImapService, email_runtime_tracker
from app.infrastructure.security import (
    create_access_token,
    generate_device_api_token,
    hash_password,
    verify_password,
)
from app.infrastructure.socketio_manager import SocketIOManager
from app.infrastructure.updater_service import (
    UnattendedUpdaterService,
    get_installed_version,
)


def _to_user_out(user: User) -> UserOut:
    return UserOut(
        id=user.id or 0,
        username=user.username,
        full_name=user.full_name,
        role=user.role,
        is_active=user.is_active,
        created_at=user.created_at,
    )


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_naive_utc(dt: datetime) -> datetime:
    return _as_utc(dt).replace(tzinfo=None)


def _to_local_str(dt: datetime) -> str:
    local_tz = datetime.now().astimezone().tzinfo
    return _as_utc(dt).astimezone(local_tz).strftime("%Y-%m-%d %H:%M:%S")


def _to_deposit_out(tx: DepositTransaction) -> DepositOut:
    audio_url = f"/static/audio/{tx.audio_filename}" if tx.audio_filename else None
    channels = parse_confirmed_channels(tx.confirmed_channels, tx.source)
    return DepositOut(
        id=tx.id or 0,
        idempotency_hash=tx.idempotency_hash,
        account_id=tx.account_id,
        account_alias=tx.account_alias,
        sender_name=tx.sender_name,
        amount_cop=f"{tx.amount_cop:.2f}",
        amount_words=tx.amount_words,
        tts_phrase=f"Pago por el valor de {tx.amount_words}",
        audio_url=audio_url,
        source=tx.source,
        confirmed_channels=channels,
        captured_at=_as_utc(tx.captured_at),
        received_at=_as_utc(tx.received_at),
    )


class AuthUseCases:
    def __init__(self, user_repo: IUserRepository, audit_repo: IAuditRepository) -> None:
        self._users = user_repo
        self._audit = audit_repo

    def requires_setup(self) -> bool:
        return self._users.count_users() == 0

    def setup_initial_admin(self, payload: SetupAdminIn, client_ip: str) -> AuthSessionOut:
        if self._users.count_users() > 0:
            raise SetupAlreadyCompletedError("El administrador inicial ya fue configurado.")

        created = self._users.create(
            User(
                id=None,
                username=payload.username.strip(),
                full_name=payload.full_name.strip(),
                password_hash=hash_password(payload.password),
                role=UserRole.ADMIN,
                is_active=True,
            )
        )
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=created.username,
                action="INITIAL_ADMIN_SETUP",
                details="Creación inicial de cuenta Administrador.",
                ip_address=client_ip,
            )
        )
        token = create_access_token(created.id or 0, created.username, created.role)
        return AuthSessionOut(user=_to_user_out(created), token=token)

    def login(self, payload: LoginIn, client_ip: str) -> AuthSessionOut:
        user = self._users.get_by_username(payload.username.strip())
        if not user or not verify_password(payload.password, user.password_hash):
            logger.warning("Intento de acceso fallido para usuario '%s' desde %s", payload.username, client_ip)
            raise UnauthorizedError("Credenciales inválidas.")
        if not user.is_active:
            raise ForbiddenError("Usuario deshabilitado por el Administrador.")

        self._audit.record(
            AuditLog(
                id=None,
                actor_username=user.username,
                action="USER_LOGIN",
                details=f"Inicio de sesión rol {user.role.value}.",
                ip_address=client_ip,
            )
        )
        token = create_access_token(user.id or 0, user.username, user.role)
        return AuthSessionOut(user=_to_user_out(user), token=token)


class DepositUseCases:
    def __init__(
        self,
        tx_repo: ITransactionRepository,
        account_repo: IAccountRepository,
        config_repo: IConfigRepository,
        tts_service: ITtsService,
        ws_manager: SocketIOManager,
        audit_repo: IAuditRepository,
    ) -> None:
        self._tx = tx_repo
        self._accounts = account_repo
        self._config = config_repo
        self._tts = tts_service
        self._ws = ws_manager
        self._audit = audit_repo

    async def ingest_deposit(self, payload: DepositIngestIn, client_ip: str) -> DepositOut:
        account = self._accounts.get_by_alias(payload.account_alias.strip())
        if not account:
            # Auto-registra una cuenta Nequi si proviene de un dispositivo autorizado con nuevo alias
            account = self._accounts.create(
                NequiAccount(
                    id=None,
                    alias=payload.account_alias.strip(),
                    phone_number="No especificado",
                    device_label=f"Android LAN ({client_ip})",
                    is_active=True,
                )
            )
            logger.info("Cuenta Nequi auto-vinculada por alias: %s", account.alias)

        if not account.is_active:
            raise ForbiddenError(f"La cuenta Nequi '{account.alias}' se encuentra inactiva.")

        tx_hash = compute_idempotency_hash(
            account_id=account.id or 0,
            sender_name=payload.sender_name,
            amount_cop=payload.amount_cop,
            captured_at=payload.captured_at,
            window_seconds=settings.IDEMPOTENCY_WINDOW_SECONDS,
        )

        existing_exact = self._tx.get_by_hash(tx_hash)
        if existing_exact:
            if existing_exact.id is not None:
                channels_now = parse_confirmed_channels(existing_exact.confirmed_channels, existing_exact.source)
                if payload.source.value not in channels_now:
                    self._tx.append_confirmed_channel(existing_exact.id, payload.source.value)
                    self._audit.record(
                        AuditLog(
                            id=None,
                            actor_username="MULTI_CHANNEL_DEDUP",
                            action="DEPOSIT_CONFIRMED_SECOND_CHANNEL",
                            details=(
                                f"Tx={existing_exact.id} Monto={payload.amount_cop} "
                                f"CanalExtra={payload.source.value}"
                            ),
                            ip_address=client_ip,
                        )
                    )
            logger.info("Depósito duplicado bloqueado por idempotencia SHA-256: %s", tx_hash[:16])
            raise DuplicateTransactionError(tx_hash)

        # Capa 2: Deduplicación semántica multicanal (Push / SMS / Email) en ventana deslizante
        captured_utc_naive = _to_naive_utc(payload.captured_at)
        dedup_window = max(settings.IDEMPOTENCY_WINDOW_SECONDS, settings.CROSS_CHANNEL_DEDUP_WINDOW_SECONDS)
        # Ventana amplia para permitir coincidencia por referencia o cercanía temporal
        lookup_start = captured_utc_naive - timedelta(seconds=max(dedup_window, 1800))
        lookup_end = captured_utc_naive + timedelta(seconds=max(dedup_window, 1800))
        candidates = self._tx.list_candidates_for_dedup(
            account_id=account.id or 0,
            amount_cop=payload.amount_cop,
            start_utc=lookup_start,
            end_utc=lookup_end,
        )
        matched_tx = find_cross_channel_duplicate(
            candidates,
            account_id=account.id or 0,
            sender_name=payload.sender_name,
            amount_cop=payload.amount_cop,
            raw_notification=payload.raw_notification,
            source=payload.source,
            captured_at=captured_utc_naive,
            window_seconds=dedup_window,
            same_channel_window_seconds=settings.IDEMPOTENCY_WINDOW_SECONDS,
        )
        if matched_tx is not None:
            if matched_tx.id is not None:
                self._tx.append_confirmed_channel(matched_tx.id, payload.source.value)
            logger.info(
                "Depósito duplicado multicanal correlacionado con tx=%s (%s -> %s, $%s)",
                matched_tx.id,
                matched_tx.source.value,
                payload.source.value,
                payload.amount_cop,
            )
            self._audit.record(
                AuditLog(
                    id=None,
                    actor_username="MULTI_CHANNEL_DEDUP",
                    action="DEPOSIT_CROSS_CHANNEL_DEDUP",
                    details=(
                        f"Tx={matched_tx.id} Alias={account.alias} Monto={payload.amount_cop} "
                        f"Base={matched_tx.source.value} Duplicado={payload.source.value}"
                    ),
                    ip_address=client_ip,
                )
            )
            raise DuplicateTransactionError(matched_tx.idempotency_hash)

        amount_words = monto_a_letras(payload.amount_cop)
        tts_phrase = build_tts_phrase(payload.amount_cop)
        sys_cfg = self._config.get_settings()

        audio_filename: Optional[str] = None
        if sys_cfg.tts_enabled:
            audio_filename = await self._tts.synthesize_deposit_phrase(
                tts_phrase,
                tx_hash,
                voice=sys_cfg.tts_voice,
            )

        saved = self._tx.create(
            DepositTransaction(
                id=None,
                idempotency_hash=tx_hash,
                account_id=account.id or 0,
                account_alias=account.alias,
                sender_name=payload.sender_name,
                amount_cop=payload.amount_cop,
                amount_words=amount_words,
                raw_notification=payload.raw_notification,
                source=payload.source,
                audio_filename=audio_filename,
                captured_at=captured_utc_naive,
                received_at=datetime.utcnow(),
                confirmed_channels=payload.source.value,
            )
        )

        dto = _to_deposit_out(saved)
        device_registry.record_deposit_activity(
            account_alias=account.alias,
            ip_address=client_ip,
            summary_text=f"Último pago: ${dto.amount_cop} ({dto.sender_name})",
        )
        await self._ws.broadcast_deposit(dto.model_dump(mode="json"))
        self._audit.record(
            AuditLog(
                id=None,
                actor_username="ANDROID_AGENT",
                action="DEPOSIT_INGESTED",
                details=f"Alias={account.alias} Monto={dto.amount_cop} Remitente={dto.sender_name}",
                ip_address=client_ip,
            )
        )
        return dto

    def get_today_for_role(self, role: UserRole) -> DailyDepositsOut:
        today = date.today()
        items = [_to_deposit_out(tx) for tx in self._tx.list_for_date(today)]
        if role == UserRole.CAJERO:
            # Cajero (Invitado) consulta únicamente los depósitos del día sin totales consolidados ni históricos
            return DailyDepositsOut(date=today, count=len(items), total_cop=None, items=items)

        count, total_cop = self._tx.get_daily_summary(today)
        return DailyDepositsOut(date=today, count=count, total_cop=total_cop, items=items)

    def get_history(
        self,
        start_date: date,
        end_date: date,
        account_id: Optional[int] = None,
    ) -> List[DepositOut]:
        rows = self._tx.list_by_range(start_date, end_date, account_id)
        return [_to_deposit_out(tx) for tx in rows]

    def export_csv(
        self,
        start_date: date,
        end_date: date,
        account_id: Optional[int] = None,
    ) -> str:
        rows = self._tx.list_by_range(start_date, end_date, account_id)
        buffer = io.StringIO()
        # BOM UTF-8 para compatibilidad directa al abrir en Excel de Windows 7/10
        buffer.write("\ufeff")
        writer = csv.writer(buffer)
        writer.writerow([
            "ID",
            "Fecha Captura",
            "Fecha Recepción",
            "Cuenta Nequi",
            "Remitente",
            "Monto COP",
            "Monto en Letras",
            "Origen Principal",
            "Canales Confirmados",
            "Hash Idempotencia SHA-256",
        ])
        for tx in rows:
            channels = ",".join(parse_confirmed_channels(tx.confirmed_channels, tx.source))
            writer.writerow([
                tx.id,
                _to_local_str(tx.captured_at),
                _to_local_str(tx.received_at),
                tx.account_alias,
                tx.sender_name,
                f"{tx.amount_cop:.2f}",
                tx.amount_words,
                tx.source.value,
                channels,
                tx.idempotency_hash,
            ])
        return buffer.getvalue()


class AdminUseCases:
    def __init__(
        self,
        user_repo: IUserRepository,
        account_repo: IAccountRepository,
        config_repo: IConfigRepository,
        audit_repo: IAuditRepository,
        tts_service: ITtsService,
        ws_manager: SocketIOManager,
    ) -> None:
        self._users = user_repo
        self._accounts = account_repo
        self._config = config_repo
        self._audit = audit_repo
        self._tts = tts_service
        self._ws = ws_manager

    def list_users(self) -> List[UserOut]:
        return [_to_user_out(u) for u in self._users.list_all()]

    def create_cashier(self, payload: CreateCashierIn, actor: str, client_ip: str) -> UserOut:
        if self._users.get_by_username(payload.username.strip()):
            raise ForbiddenError("El nombre de usuario ya existe.")
        created = self._users.create(
            User(
                id=None,
                username=payload.username.strip(),
                full_name=payload.full_name.strip(),
                password_hash=hash_password(payload.password),
                role=payload.role,
                is_active=True,
            )
        )
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="CREATE_USER",
                details=f"Usuario creado: {created.username} ({created.role.value})",
                ip_address=client_ip,
            )
        )
        return _to_user_out(created)

    def reset_user_password(self, user_id: int, new_password: str, actor: str, client_ip: str) -> UserOut:
        updated = self._users.update_password(user_id, hash_password(new_password))
        if not updated:
            raise ResourceNotFoundError("Usuario no encontrado.")
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="RESET_USER_PASSWORD",
                details=f"Contraseña actualizada para {updated.username}",
                ip_address=client_ip,
            )
        )
        return _to_user_out(updated)

    def get_devices_overview(self) -> DevicesOverviewOut:
        summary = device_registry.summarize_overall()
        devices = summary["devices"]
        android_out = [
            AndroidDeviceOut(
                device_id=d.device_id,
                device_model=d.device_model,
                account_alias=d.account_alias,
                ip_address=d.ip_address,
                app_version=d.app_version,
                listener_enabled=d.listener_enabled,
                listener_connected=d.listener_connected,
                battery_unrestricted=d.battery_unrestricted,
                pending_queue_count=d.pending_queue_count,
                seconds_since_seen=d.seconds_since_seen(),
                status_code=d.status_code(),
                status_label=d.status_label(),
                last_event_text=d.last_event_text,
                sms_capture_enabled=d.sms_capture_enabled,
                sms_permission_granted=d.sms_permission_granted,
            )
            for d in devices
        ]
        pos_clients = [
            PosClientOut(**item) for item in self._ws.get_connected_clients_snapshot()
        ]
        return DevicesOverviewOut(
            overall_state=str(summary["state"]),
            overall_text=str(summary["text"]),
            online_count=int(summary["online_count"]),
            listening_count=int(summary["listening_count"]),
            android_devices=android_out,
            active_pos_clients=len(pos_clients),
            pos_clients=pos_clients,
        )

    def toggle_user(self, user_id: int, is_active: bool, actor: str, client_ip: str) -> UserOut:
        updated = self._users.set_active(user_id, is_active)
        if not updated:
            raise ResourceNotFoundError("Usuario no encontrado.")
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="TOGGLE_USER",
                details=f"Usuario {updated.username} is_active={is_active}",
                ip_address=client_ip,
            )
        )
        return _to_user_out(updated)

    def list_accounts(self) -> List[NequiAccountOut]:
        return [
            NequiAccountOut(
                id=a.id or 0,
                alias=a.alias,
                phone_number=a.phone_number,
                device_label=a.device_label,
                is_active=a.is_active,
                created_at=a.created_at,
            )
            for a in self._accounts.list_all()
        ]

    def create_account(self, payload: NequiAccountIn, actor: str, client_ip: str) -> NequiAccountOut:
        if self._accounts.get_by_alias(payload.alias.strip()):
            raise ForbiddenError("Ya existe una cuenta Nequi con ese alias.")
        created = self._accounts.create(
            NequiAccount(
                id=None,
                alias=payload.alias.strip(),
                phone_number=payload.phone_number.strip(),
                device_label=payload.device_label.strip(),
                is_active=True,
            )
        )
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="CREATE_NEQUI_ACCOUNT",
                details=f"Alias={created.alias} Cel={created.phone_number}",
                ip_address=client_ip,
            )
        )
        return NequiAccountOut(
            id=created.id or 0,
            alias=created.alias,
            phone_number=created.phone_number,
            device_label=created.device_label,
            is_active=created.is_active,
            created_at=created.created_at,
        )

    def get_server_config(self) -> ServerConfigOut:
        cfg = self._config.get_settings()
        return ServerConfigOut(
            app_version=get_installed_version(),
            lan_ip=detect_lan_ip(),
            server_port=cfg.server_port,
            api_token=cfg.api_token,
            tts_enabled=cfg.tts_enabled,
            tts_voice=cfg.tts_voice,
            github_repo=cfg.github_repo,
            auto_update_enabled=cfg.auto_update_enabled,
            active_pos_clients=self._ws.get_active_client_count(),
            updated_at=cfg.updated_at,
        )

    def update_server_config(self, payload: UpdateConfigIn, actor: str, client_ip: str) -> ServerConfigOut:
        current = self._config.get_settings()
        raw_repo = payload.github_repo.strip() if payload.github_repo is not None else current.github_repo
        raw_repo = raw_repo.replace("https://github.com/", "").replace("http://github.com/", "").strip("/")
        if raw_repo.endswith(".git"):
            raw_repo = raw_repo[:-4]

        saved = self._config.save_settings(
            ServerSettings(
                api_token=current.api_token,
                server_port=payload.server_port if payload.server_port is not None else current.server_port,
                tts_enabled=payload.tts_enabled if payload.tts_enabled is not None else current.tts_enabled,
                tts_voice=payload.tts_voice.strip() if payload.tts_voice is not None else current.tts_voice,
                github_repo=raw_repo or current.github_repo,
                auto_update_enabled=(
                    payload.auto_update_enabled
                    if payload.auto_update_enabled is not None
                    else current.auto_update_enabled
                ),
                email_enabled=current.email_enabled,
                email_imap_host=current.email_imap_host,
                email_imap_port=current.email_imap_port,
                email_username=current.email_username,
                email_password=current.email_password,
                email_account_alias=current.email_account_alias,
                email_poll_seconds=current.email_poll_seconds,
                email_folder=current.email_folder,
                email_last_uid=current.email_last_uid,
            )
        )
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="UPDATE_CONFIG",
                details=f"Port={saved.server_port}, TTS={saved.tts_enabled}, Voice={saved.tts_voice}, Repo={saved.github_repo}",
                ip_address=client_ip,
            )
        )
        return self.get_server_config()

    def rotate_api_token(self, actor: str, client_ip: str) -> ServerConfigOut:
        current = self._config.get_settings()
        self._config.save_settings(
            ServerSettings(
                api_token=generate_device_api_token(),
                server_port=current.server_port,
                tts_enabled=current.tts_enabled,
                tts_voice=current.tts_voice,
                github_repo=current.github_repo,
                auto_update_enabled=current.auto_update_enabled,
                email_enabled=current.email_enabled,
                email_imap_host=current.email_imap_host,
                email_imap_port=current.email_imap_port,
                email_username=current.email_username,
                email_password=current.email_password,
                email_account_alias=current.email_account_alias,
                email_poll_seconds=current.email_poll_seconds,
                email_folder=current.email_folder,
                email_last_uid=current.email_last_uid,
            )
        )
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="ROTATE_API_TOKEN",
                details="Token de vinculación Android rotado.",
                ip_address=client_ip,
            )
        )
        return self.get_server_config()

    async def check_updates(self) -> UpdateCheckOut:
        cfg = self._config.get_settings()
        updater = UnattendedUpdaterService()
        res = await updater.check_for_updates(cfg.github_repo)
        return UpdateCheckOut(
            status=res.status,
            current_version=res.current_version,
            latest_version=res.latest_version,
            update_available=res.update_available,
            message=res.message,
            release_notes=res.release_notes,
            server_download_url=res.server_download_url,
            client_download_url=res.client_download_url,
            sha256_sums_url=res.sha256_sums_url,
        )

    async def install_unattended_update(self, actor: str, client_ip: str) -> UpdateInstallOut:
        cfg = self._config.get_settings()
        updater = UnattendedUpdaterService()
        check = await updater.check_for_updates(cfg.github_repo)
        if not check.update_available:
            return UpdateInstallOut(
                status="up_to_date",
                message=check.message,
                target_version=check.current_version,
            )
        if not check.server_download_url:
            raise ResourceNotFoundError(
                "El release no contiene el ejecutable NequiPayPOS_Server_Win10_11.exe."
            )

        await updater.download_and_schedule_unattended_install(
            download_url=check.server_download_url,
            sha256_sums_url=check.sha256_sums_url,
        )
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="UNATTENDED_UPDATE",
                details=f"Actualización desatendida v{check.current_version} -> v{check.latest_version}",
                ip_address=client_ip,
            )
        )

        async def _exit_after_response() -> None:
            await asyncio.sleep(1.2)
            os._exit(0)

        asyncio.create_task(_exit_after_response())
        return UpdateInstallOut(
            status="installing",
            message=f"Actualizando desatendidamente a v{check.latest_version}. El servidor se reiniciará en segundos.",
            target_version=check.latest_version,
        )

    def generate_qr_config(self) -> QrConfigOut:
        cfg = self._config.get_settings()
        lan_ip = detect_lan_ip()
        payload = json.dumps(
            {
                "server_ip": lan_ip,
                "server_port": cfg.server_port,
                "api_token": cfg.api_token,
                "protocol": "http",
            },
            separators=(",", ":"),
        )
        qr = qrcode.QRCode(version=1, box_size=8, border=2)
        qr.add_data(payload)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64_img = base64.b64encode(buf.getvalue()).decode("ascii")
        return QrConfigOut(
            qr_payload_json=payload,
            qr_image_base64=f"data:image/png;base64,{b64_img}",
            lan_ip=lan_ip,
            server_port=cfg.server_port,
        )

    async def test_sound(self, amount: Decimal) -> dict:
        sys_cfg = self._config.get_settings()
        phrase = build_tts_phrase(amount)
        audio_file = await self._tts.synthesize_deposit_phrase(
            phrase,
            f"test_{int(amount)}",
            voice=sys_cfg.tts_voice,
        )
        payload = {
            "id": 0,
            "idempotency_hash": "test-sound",
            "account_id": 0,
            "account_alias": "PRUEBA DE AUDIO",
            "sender_name": "Sistema POS",
            "amount_cop": f"{amount:.2f}",
            "amount_words": monto_a_letras(amount),
            "tts_phrase": phrase,
            "tts_voice": sys_cfg.tts_voice,
            "audio_url": f"/static/audio/{audio_file}" if audio_file else None,
            "source": "MANUAL_TEST",
            "captured_at": datetime.utcnow().isoformat(),
            "received_at": datetime.utcnow().isoformat(),
        }
        await self._ws.broadcast_deposit(payload)
        return payload

    def get_email_config(self) -> EmailConfigOut:
        cfg = self._config.get_settings()
        snap = email_runtime_tracker.snapshot()
        return EmailConfigOut(
            email_enabled=cfg.email_enabled,
            email_imap_host=cfg.email_imap_host,
            email_imap_port=cfg.email_imap_port,
            email_username=cfg.email_username,
            email_password_configured=bool(cfg.email_password),
            email_account_alias=cfg.email_account_alias,
            email_poll_seconds=cfg.email_poll_seconds,
            email_folder=cfg.email_folder,
            email_last_uid=cfg.email_last_uid,
            runtime_state=str(snap["state"]),
            runtime_message=str(snap["message"]),
            last_checked_at=snap["last_checked_at"],
            captured_count=int(snap["captured_count"]),
            dedup_count=int(snap["dedup_count"]),
        )

    def update_email_config(
        self,
        payload: UpdateEmailConfigIn,
        actor: str,
        client_ip: str,
    ) -> EmailConfigOut:
        current = self._config.get_settings()
        new_password = current.email_password
        if payload.clear_password:
            new_password = ""
        elif payload.email_password is not None and payload.email_password != "":
            new_password = payload.email_password

        new_username = payload.email_username.strip() if payload.email_username is not None else current.email_username
        new_host = payload.email_imap_host.strip() if payload.email_imap_host is not None else current.email_imap_host
        new_folder = payload.email_folder.strip() if payload.email_folder is not None else current.email_folder
        reset_needed = payload.reset_cursor or new_username != current.email_username or new_folder != current.email_folder
        new_enabled = payload.email_enabled if payload.email_enabled is not None else current.email_enabled

        saved = self._config.save_settings(
            ServerSettings(
                api_token=current.api_token,
                server_port=current.server_port,
                tts_enabled=current.tts_enabled,
                tts_voice=current.tts_voice,
                github_repo=current.github_repo,
                auto_update_enabled=current.auto_update_enabled,
                email_enabled=new_enabled,
                email_imap_host=new_host,
                email_imap_port=payload.email_imap_port if payload.email_imap_port is not None else current.email_imap_port,
                email_username=new_username,
                email_password=new_password,
                email_account_alias=(
                    payload.email_account_alias.strip()
                    if payload.email_account_alias is not None
                    else current.email_account_alias
                ),
                email_poll_seconds=(
                    payload.email_poll_seconds
                    if payload.email_poll_seconds is not None
                    else current.email_poll_seconds
                ),
                email_folder=new_folder,
                email_last_uid=0 if reset_needed else current.email_last_uid,
            )
        )
        if not saved.email_enabled:
            email_runtime_tracker.set_status("disabled", "Canal correo IMAP desactivado (opcional)")
        else:
            email_runtime_tracker.set_status("active", f"Esperando próximo ciclo IMAP ({saved.email_username})")

        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="UPDATE_EMAIL_CONFIG",
                details=f"Enabled={saved.email_enabled} Host={saved.email_imap_host}:{saved.email_imap_port} User={saved.email_username}",
                ip_address=client_ip,
            )
        )
        return self.get_email_config()

    async def test_email_config(self, payload: UpdateEmailConfigIn) -> EmailTestResultOut:
        current = self._config.get_settings()
        host = (payload.email_imap_host or current.email_imap_host).strip()
        port = payload.email_imap_port or current.email_imap_port
        username = (payload.email_username if payload.email_username is not None else current.email_username).strip()
        password = payload.email_password if (payload.email_password is not None and payload.email_password != "") else current.email_password
        folder = (payload.email_folder or current.email_folder).strip() or "INBOX"
        ok, msg = await asyncio.to_thread(
            EmailImapService.test_connection,
            host,
            port,
            username,
            password,
            folder,
        )
        return EmailTestResultOut(ok=ok, message=msg)
