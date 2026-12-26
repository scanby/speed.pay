import asyncio
import base64
import csv
import hmac
import io
import json
import os
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Dict, List, Optional, Set

import qrcode

from app.application.dtos import (
    AccountMetricOut,
    AndroidDeviceOut,
    AuthSessionOut,
    CreateCashierIn,
    DailyDepositsOut,
    DailyMetricsOut,
    DepositIngestIn,
    DepositOut,
    DevicesOverviewOut,
    DisplaySettings,
    EmailConfigOut,
    EmailTestResultOut,
    HourlyMetricOut,
    LoginIn,
    NequiAccountIn,
    NequiAccountOut,
    PosClientOut,
    ProviderMetricOut,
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
    PROVIDER_NEQUI,
    AuditLog,
    DepositNotice,
    DepositSource,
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
    build_test_phrase,
    build_tts_phrase,
    compute_idempotency_hash,
    extract_reference_code,
    find_cross_channel_duplicate,
    monto_a_letras,
    parse_confirmed_channels,
)
from app.infrastructure.config import detect_lan_ip, logger, settings
from app.infrastructure.database import SessionLocal
from app.infrastructure.device_registry import device_registry
from app.infrastructure.email_listener import EmailImapService, email_runtime_tracker
from app.infrastructure.repositories_impl import SqlAlchemyTransactionRepository
from app.infrastructure.security import (
    api_token_fingerprint,
    create_access_token,
    derive_pos_client_code,
    generate_device_api_token,
    hash_password,
    signed_audio_url,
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
    audio_url = signed_audio_url(tx.audio_filename) if tx.audio_filename else None
    channels = parse_confirmed_channels(tx.confirmed_channels, tx.source)
    return DepositOut(
        id=tx.id or 0,
        idempotency_hash=tx.idempotency_hash,
        account_id=tx.account_id,
        account_alias=tx.account_alias,
        sender_name=tx.sender_name,
        amount_cop=f"{tx.amount_cop:.2f}",
        amount_words=tx.amount_words,
        tts_phrase=build_tts_phrase(tx.amount_cop, tx.provider),
        audio_url=audio_url,
        source=tx.source,
        provider=tx.provider,
        confirmed_channels=channels,
        is_test=tx.source == DepositSource.MANUAL_TEST,
        captured_at=_as_utc(tx.captured_at),
        received_at=_as_utc(tx.received_at),
    )


_METRIC_CHANNELS = {
    DepositSource.ANDROID_NOTIFICATION.value: "push",
    DepositSource.ANDROID_SMS.value: "sms",
    DepositSource.EMAIL_IMAP.value: "email",
}


def _cop(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def _daily_metrics(txs: List[DepositTransaction]) -> DailyMetricsOut:
    """Resume los pagos de un día. Suma en Decimal: SQLite sumaría en coma flotante."""
    amounts = [tx.amount_cop for tx in txs]
    total = sum(amounts, Decimal(0))
    by_channel = dict.fromkeys(_METRIC_CHANNELS.values(), 0)
    by_account: Dict[int, List[DepositTransaction]] = defaultdict(list)
    by_provider: Dict[str, List[Decimal]] = defaultdict(list)
    by_hour: Dict[int, List[Decimal]] = defaultdict(list)
    for tx in txs:
        by_account[tx.account_id].append(tx)
        by_provider[tx.provider].append(tx.amount_cop)
        by_hour[_as_utc(tx.captured_at).astimezone().hour].append(tx.amount_cop)
        for channel in parse_confirmed_channels(tx.confirmed_channels, tx.source):
            if channel in _METRIC_CHANNELS:
                by_channel[_METRIC_CHANNELS[channel]] += 1

    accounts = [
        (max(group, key=lambda tx: tx.captured_at).account_alias, len(group), sum(tx.amount_cop for tx in group))
        for group in by_account.values()
    ]
    accounts.sort(key=lambda row: (-row[2], row[0]))
    return DailyMetricsOut(
        sales_total_cop=_cop(total),
        deposit_count=len(txs),
        average_ticket_cop=_cop(total / len(txs) if txs else total),
        max_deposit_cop=_cop(max(amounts, default=Decimal(0))),
        min_deposit_cop=_cop(min(amounts, default=Decimal(0))),
        last_deposit_at=max((_as_utc(tx.captured_at) for tx in txs), default=None),
        by_account=[
            AccountMetricOut(account_alias=alias, count=count, total_cop=_cop(subtotal))
            for alias, count, subtotal in accounts
        ],
        by_provider=[
            ProviderMetricOut(provider=provider, count=len(values), total_cop=_cop(sum(values)))
            for provider, values in sorted(by_provider.items(), key=lambda row: (-sum(row[1]), row[0]))
        ],
        by_channel=by_channel,
        hourly_totals=[
            HourlyMetricOut(hour=hour, count=len(values), total_cop=_cop(sum(values)))
            for hour, values in sorted(by_hour.items())
        ],
    )


# asyncio solo guarda referencias débiles a las tareas: sin esto podrían desaparecer a medias
_background_tasks: Set[asyncio.Task] = set()


async def _deliver_audio(
    tts: ITtsService, ws: SocketIOManager, dto: DepositOut, audio_key: str, voice: str
) -> None:
    """Genera el audio de un aviso ya difundido y lo envía a las cajas."""
    filename: Optional[str] = None
    try:
        filename = await tts.synthesize_deposit_phrase(dto.tts_phrase, audio_key, voice=voice)
        if filename and dto.id:
            # La sesión de la petición original ya se cerró
            with SessionLocal() as db:
                SqlAlchemyTransactionRepository(db).set_audio_filename(dto.id, filename)
    except Exception:
        logger.exception("Falló la voz del aviso (tx=%s).", dto.id)

    payload = {
        "id": dto.id,
        "audio_url": signed_audio_url(filename) if filename else None,
        "tts_phrase": dto.tts_phrase,
        "tts_enabled": True,
        "is_test": dto.is_test,
        "provider": dto.provider,
    }
    if not filename:
        payload["fallback_browser"] = True
    try:
        await ws.broadcast_audio_ready(payload)
    except Exception:
        logger.exception("No se pudo enviar el audio a las cajas (tx=%s).", dto.id)


def _test_audio_key(amount: Decimal) -> str:
    return f"prueba_{int(amount)}"


def _build_test_notice(
    amount: Decimal, alias: str, sender: str, audio_filename: Optional[str] = None, provider: str = PROVIDER_NEQUI
) -> DepositOut:
    """Aviso de prueba para las cajas. Usa id 0 porque no se guarda como pago."""
    now = datetime.now(timezone.utc)
    return DepositOut(
        id=0,
        idempotency_hash="prueba",
        account_id=0,
        account_alias=alias,
        sender_name=sender,
        amount_cop=f"{amount:.2f}",
        amount_words=monto_a_letras(amount),
        tts_phrase=build_test_phrase(amount),
        audio_url=signed_audio_url(audio_filename) if audio_filename else None,
        is_test=True,
        source=DepositSource.MANUAL_TEST,
        provider=provider,
        confirmed_channels=[DepositSource.MANUAL_TEST.value],
        captured_at=now,
        received_at=now,
    )


def _csv_text(value: str) -> str:
    """Evita que Excel ejecute como fórmula un texto recibido de fuera."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


class AuthUseCases:
    def __init__(
        self,
        user_repo: IUserRepository,
        audit_repo: IAuditRepository,
        config_repo: Optional[IConfigRepository] = None,
    ) -> None:
        self._users = user_repo
        self._audit = audit_repo
        self._config = config_repo

    def requires_setup(self) -> bool:
        return self._users.count_users() == 0

    def kiosk_autologin_enabled(self) -> bool:
        if self._config is None:
            return False
        return bool(self._config.get_settings().kiosk_autologin_enabled)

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
        token = create_access_token(created.id or 0, created.username, created.role, created.token_version)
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
                details=f"Inicio de sesión rol {user.role.value} (recordar={bool(payload.remember_me)}).",
                ip_address=client_ip,
            )
        )
        ttl = settings.JWT_REMEMBER_DAYS * 24 * 60 if payload.remember_me else None
        token = create_access_token(
            user.id or 0,
            user.username,
            user.role,
            user.token_version,
            expires_minutes=ttl,
        )
        return AuthSessionOut(user=_to_user_out(user), token=token)

    def kiosk_login(self, pos_code: str, pos_label: Optional[str], client_ip: str) -> AuthSessionOut:
        if self.requires_setup():
            raise ForbiddenError("Completa primero la configuración inicial del administrador.")
        if self._config is None:
            raise ForbiddenError("El autologin de cajas no está disponible.")
        cfg = self._config.get_settings()
        if not cfg.kiosk_autologin_enabled:
            raise ForbiddenError("El autologin de cajas está desactivado en Configuración.")

        given = (pos_code or "").strip().upper()
        expected = derive_pos_client_code(cfg.api_token)
        if not given or not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
            logger.warning("Intento fallido de autologin de caja desde %s", client_ip)
            raise UnauthorizedError("Código de caja inválido.")

        label = " ".join((pos_label or "Caja POS").strip().split())[:80] or "Caja POS"
        self._audit.record(
            AuditLog(
                id=None,
                actor_username="caja_kiosco",
                action="KIOSK_AUTOLOGIN",
                details=f"Autologin de caja en modo CAJERO ({label}).",
                ip_address=client_ip,
            )
        )
        token = create_access_token(
            user_id=0,
            username="caja_kiosco",
            role=UserRole.CAJERO,
            token_version=1,
            expires_minutes=settings.JWT_REMEMBER_DAYS * 24 * 60,
            extra_claims={
                "kiosk": True,
                "tk_fp": api_token_fingerprint(cfg.api_token),
                "full_name": label,
            },
        )
        return AuthSessionOut(
            user=UserOut(
                id=0,
                username="caja_kiosco",
                full_name=label,
                role=UserRole.CAJERO,
                is_active=True,
                created_at=datetime.utcnow(),
            ),
            token=token,
        )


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

        # Una prueba nunca es un pago: no se guarda como tal ni se compara con pagos reales
        if payload.source == DepositSource.MANUAL_TEST:
            return await self._announce_device_test(payload, account, client_ip)

        # El vigilante de avisos perdidos solo mide la app de Nequi
        watches_push = payload.provider == PROVIDER_NEQUI
        if watches_push and payload.source == DepositSource.ANDROID_NOTIFICATION:
            device_registry.record_push(account.alias)

        captured_utc_naive = _to_naive_utc(payload.captured_at)
        reference = extract_reference_code(payload.raw_notification)
        notice = DepositNotice(
            notice_hash=compute_idempotency_hash(
                account_id=account.id or 0,
                source=payload.source,
                sender_name=payload.sender_name,
                amount_cop=payload.amount_cop,
                captured_at=captured_utc_naive,
                raw_notification=payload.raw_notification,
                provider=payload.provider,
            ),
            account_id=account.id or 0,
            source=payload.source,
            sender_name=payload.sender_name,
            amount_cop=payload.amount_cop,
            raw_notification=payload.raw_notification,
            captured_at=captured_utc_naive,
            reference_code=reference,
            provider=payload.provider,
        )

        if self._tx.notice_exists(notice.notice_hash):
            logger.info("Aviso repetido, ya recibido: %s", notice.notice_hash[:16])
            raise DuplicateTransactionError(notice.notice_hash)

        matched_tx = self._find_payment_of(notice)
        push_seen = matched_tx is not None and DepositSource.ANDROID_NOTIFICATION.value in parse_confirmed_channels(
            matched_tx.confirmed_channels, matched_tx.source
        )
        if watches_push and payload.source != DepositSource.ANDROID_NOTIFICATION and not push_seen:
            device_registry.expect_push(account.alias, captured_utc_naive)
        if matched_tx is not None and matched_tx.id is not None:
            logger.info(
                "Aviso vinculado a un pago ya guardado: tx=%s (%s -> %s, $%s)",
                matched_tx.id,
                matched_tx.source.value,
                payload.source.value,
                payload.amount_cop,
            )
            self._tx.link_notice(
                matched_tx.id,
                notice,
                AuditLog(
                    id=None,
                    actor_username="MULTI_CHANNEL_DEDUP",
                    action="DEPOSIT_CROSS_CHANNEL_DEDUP",
                    details=(
                        f"Tx={matched_tx.id} Alias={account.alias} Monto={payload.amount_cop} "
                        f"Base={matched_tx.source.value} Duplicado={payload.source.value}"
                    ),
                    ip_address=client_ip,
                ),
            )
            raise DuplicateTransactionError(matched_tx.idempotency_hash)

        # Se guarda antes de generar el audio: sin ningún await entre la búsqueda de duplicados y el
        # guardado, dos canales simultáneos no se registran dos veces, y un fallo de voz no pierde el pago.
        saved = self._tx.register_deposit(
            DepositTransaction(
                id=None,
                idempotency_hash=notice.notice_hash,
                account_id=account.id or 0,
                account_alias=account.alias,
                sender_name=payload.sender_name,
                amount_cop=payload.amount_cop,
                amount_words=monto_a_letras(payload.amount_cop),
                raw_notification=payload.raw_notification,
                source=payload.source,
                audio_filename=None,
                captured_at=captured_utc_naive,
                received_at=datetime.utcnow(),
                confirmed_channels=payload.source.value,
                provider=payload.provider,
            ),
            notice,
            AuditLog(
                id=None,
                actor_username="EMAIL_IMAP" if payload.source == DepositSource.EMAIL_IMAP else "ANDROID_AGENT",
                action="DEPOSIT_INGESTED",
                details=(
                    f"Alias={account.alias} Billetera={payload.provider} Canal={payload.source.value} "
                    f"Monto={payload.amount_cop} Remitente={payload.sender_name}"
                ),
                ip_address=client_ip,
            ),
        )

        # Desde aquí el pago ya está a salvo: ni la voz ni la difusión pueden hacer fallar la respuesta.
        if payload.source in (DepositSource.ANDROID_NOTIFICATION, DepositSource.ANDROID_SMS):
            device_registry.record_deposit_activity(
                account_alias=account.alias,
                ip_address=client_ip,
                summary_text=f"Último pago: ${saved.amount_cop:.2f} ({saved.sender_name})",
            )
        return await self._announce(_to_deposit_out(saved), notice.notice_hash)

    def _find_payment_of(self, notice: DepositNotice) -> Optional[DepositTransaction]:
        """Busca un pago ya guardado al que corresponda este aviso."""
        if notice.reference_code:
            margin = timedelta(hours=settings.REFERENCE_DEDUP_WINDOW_HOURS)
            same_reference = self._tx.find_by_reference(
                notice.account_id,
                notice.amount_cop,
                notice.reference_code,
                notice.captured_at - margin,
                notice.captured_at + margin,
                notice.provider,
            )
            if same_reference is not None:
                return same_reference

        window = settings.CROSS_CHANNEL_DEDUP_WINDOW_SECONDS
        candidates = self._tx.list_candidates_for_dedup(
            account_id=notice.account_id,
            amount_cop=notice.amount_cop,
            start_utc=notice.captured_at - timedelta(seconds=window),
            end_utc=notice.captured_at + timedelta(seconds=window),
            # Con referencia propia, un pago que ya tiene otra referencia es otro pago
            without_reference=notice.reference_code is not None,
            provider=notice.provider,
        )
        return find_cross_channel_duplicate(
            candidates,
            account_id=notice.account_id,
            sender_name=notice.sender_name,
            amount_cop=notice.amount_cop,
            raw_notification=notice.raw_notification,
            source=notice.source,
            captured_at=notice.captured_at,
            window_seconds=window,
            provider=notice.provider,
        )

    async def _announce_device_test(
        self, payload: DepositIngestIn, account: NequiAccount, client_ip: str
    ) -> DepositOut:
        self._audit.record(
            AuditLog(
                id=None,
                actor_username="MANUAL_TEST",
                action="DEVICE_TEST",
                details=f"Alias={account.alias} Monto={payload.amount_cop} (prueba, no es un pago)",
                ip_address=client_ip,
            )
        )
        dto = _build_test_notice(
            payload.amount_cop, account.alias, payload.sender_name, provider=payload.provider
        )
        return await self._announce(dto, _test_audio_key(payload.amount_cop))

    async def _announce(self, dto: DepositOut, audio_key: str) -> DepositOut:
        """Avisa a las cajas sin esperar a la voz: si no está en caché, el audio llega después."""
        sys_cfg = self._config.get_settings()
        cached_audio = getattr(self._tts, "get_cached_audio", None)
        filename: Optional[str] = None
        pending = False
        if sys_cfg.tts_enabled:
            try:
                if cached_audio is None:
                    filename = await self._tts.synthesize_deposit_phrase(
                        dto.tts_phrase, audio_key, voice=sys_cfg.tts_voice
                    )
                else:
                    filename = cached_audio(dto.tts_phrase, sys_cfg.tts_voice)
                    pending = filename is None
            except Exception:
                logger.exception("Falló la voz del aviso (tx=%s).", dto.id)
            if filename and dto.id:
                self._tx.set_audio_filename(dto.id, filename)

        dto = dto.model_copy(update={
            "audio_url": signed_audio_url(filename) if filename else None,
            "tts_enabled": sys_cfg.tts_enabled,
            "tts_pending": pending,
        })
        try:
            await self._ws.broadcast_deposit(dto.model_dump(mode="json"))
        except Exception:
            # Las cajas recargan los movimientos al reconectar
            logger.exception("No se pudo avisar a las cajas (tx=%s).", dto.id)

        if pending:
            task = asyncio.create_task(_deliver_audio(self._tts, self._ws, dto, audio_key, sys_cfg.tts_voice))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
        return dto

    def get_today_for_role(self, role: UserRole) -> DailyDepositsOut:
        today = date.today()
        txs = self._tx.list_for_date(today)
        items = [_to_deposit_out(tx) for tx in txs]
        # El cajero solo ve los totales de hoy, y solo si el administrador lo permite; nunca el histórico
        if role != UserRole.ADMIN and not self._config.get_settings().cashier_can_view_totals:
            return DailyDepositsOut(date=today, count=len(items), items=items)

        metrics = _daily_metrics(txs)
        return DailyDepositsOut(
            date=today, count=len(items), total_cop=metrics.sales_total_cop, metrics=metrics, items=items
        )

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
            "Billetera",
        ])
        for tx in rows:
            channels = ",".join(parse_confirmed_channels(tx.confirmed_channels, tx.source))
            writer.writerow([
                tx.id,
                _to_local_str(tx.captured_at),
                _to_local_str(tx.received_at),
                _csv_text(tx.account_alias),
                _csv_text(tx.sender_name),
                f"{tx.amount_cop:.2f}",
                tx.amount_words,
                tx.source.value,
                channels,
                tx.idempotency_hash,
                tx.provider,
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
        disconnect = getattr(self._ws, "disconnect_matching", None)
        if disconnect is not None:
            disconnect(lambda info: not info.get("kiosk") and info.get("user_id") == user_id)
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
        health = {d.device_id: d.nequi_health() for d in devices}
        android_out = [
            AndroidDeviceOut(
                **asdict(d.telemetry),
                nequi_health_state=health[d.device_id][0],
                health_warnings=health[d.device_id][1],
                nequi_push_degraded=d.is_push_degraded(),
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
            nequi_health_state=str(summary["nequi_health_state"]),
            health_warnings=list(summary["health_warnings"]),
            android_devices=android_out,
            active_pos_clients=len(pos_clients),
            pos_clients=pos_clients,
        )

    def toggle_user(self, user_id: int, is_active: bool, actor: str, client_ip: str) -> UserOut:
        if not is_active and self._users.is_last_active_admin(user_id):
            raise ForbiddenError("Es el único administrador activo: activa o crea otro antes de deshabilitarlo.")
        updated = self._users.set_active(user_id, is_active)
        if not updated:
            raise ResourceNotFoundError("Usuario no encontrado.")
        if not is_active:
            disconnect = getattr(self._ws, "disconnect_matching", None)
            if disconnect is not None:
                disconnect(lambda info: not info.get("kiosk") and info.get("user_id") == user_id)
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
            pos_client_code=derive_pos_client_code(cfg.api_token),
            tts_enabled=cfg.tts_enabled,
            tts_voice=cfg.tts_voice,
            github_repo=cfg.github_repo,
            auto_update_enabled=cfg.auto_update_enabled,
            cashier_can_view_totals=cfg.cashier_can_view_totals,
            kiosk_autologin_enabled=cfg.kiosk_autologin_enabled,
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
            replace(
                current,
                server_port=payload.server_port if payload.server_port is not None else current.server_port,
                tts_enabled=payload.tts_enabled if payload.tts_enabled is not None else current.tts_enabled,
                tts_voice=payload.tts_voice.strip() if payload.tts_voice is not None else current.tts_voice,
                github_repo=raw_repo or current.github_repo,
                auto_update_enabled=(
                    payload.auto_update_enabled
                    if payload.auto_update_enabled is not None
                    else current.auto_update_enabled
                ),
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

    def update_display_settings(self, payload: DisplaySettings, actor: str, client_ip: str) -> DisplaySettings:
        current = self._config.get_settings()
        kiosk_enabled = (
            current.kiosk_autologin_enabled
            if payload.kiosk_autologin_enabled is None
            else bool(payload.kiosk_autologin_enabled)
        )
        saved = self._config.save_settings(
            replace(
                current,
                cashier_can_view_totals=payload.cashier_can_view_totals,
                kiosk_autologin_enabled=kiosk_enabled,
            )
        )
        if not saved.kiosk_autologin_enabled:
            disconnect = getattr(self._ws, "disconnect_matching", None)
            if disconnect is not None:
                disconnect(lambda info: info.get("kiosk") is True)
        self._audit.record(
            AuditLog(
                id=None,
                actor_username=actor,
                action="UPDATE_DISPLAY_SETTINGS",
                details=f"CashierTotals={saved.cashier_can_view_totals} KioskAutologin={saved.kiosk_autologin_enabled}",
                ip_address=client_ip,
            )
        )
        return DisplaySettings(
            cashier_can_view_totals=saved.cashier_can_view_totals,
            kiosk_autologin_enabled=saved.kiosk_autologin_enabled,
        )

    def rotate_api_token(self, actor: str, client_ip: str) -> ServerConfigOut:
        current = self._config.get_settings()
        self._config.save_settings(replace(current, api_token=generate_device_api_token()))
        disconnect = getattr(self._ws, "disconnect_matching", None)
        if disconnect is not None:
            disconnect(lambda info: info.get("kiosk") is True or info.get("auth_kind") in ("pos_code", "api_token"))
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
        audio_file = await self._tts.synthesize_deposit_phrase(
            build_test_phrase(amount),
            _test_audio_key(amount),
            voice=sys_cfg.tts_voice,
        )
        payload = _build_test_notice(amount, "PRUEBA DE AUDIO", "Sistema POS", audio_file).model_dump(mode="json")
        payload["tts_voice"] = sys_cfg.tts_voice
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
            email_last_uid=max(0, cfg.email_last_uid),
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
        reset_needed = payload.reset_cursor or new_host != current.email_imap_host or new_username != current.email_username or new_folder != current.email_folder
        new_enabled = payload.email_enabled if payload.email_enabled is not None else current.email_enabled

        saved = self._config.save_settings(
            replace(
                current,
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
