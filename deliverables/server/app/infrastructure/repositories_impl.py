from __future__ import annotations

import secrets
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Iterator, List, Optional, Tuple

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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
from app.domain.exceptions import DuplicateTransactionError
from app.domain.repositories import (
    IAccountRepository,
    IAuditRepository,
    IConfigRepository,
    ITransactionRepository,
    IUserRepository,
)
from app.domain.services import merge_confirmed_channels
from app.infrastructure.config import settings
from app.infrastructure.database import (
    AuditLogModel,
    DepositNoticeModel,
    DepositTransactionModel,
    NequiAccountModel,
    SystemConfigModel,
    UserModel,
)


class SqlAlchemyUserRepository(IUserRepository):
    def __init__(self, db: Session) -> None:
        self._db = db

    @staticmethod
    def _to_entity(row: UserModel) -> User:
        return User(
            id=row.id,
            username=row.username,
            full_name=row.full_name,
            password_hash=row.password_hash,
            role=UserRole(row.role),
            is_active=row.is_active,
            created_at=row.created_at,
            token_version=row.token_version,
        )

    def count_users(self) -> int:
        return self._db.query(func.count(UserModel.id)).scalar() or 0

    def get_by_username(self, username: str) -> Optional[User]:
        normalized = username.strip().lower()
        row = self._db.query(UserModel).filter(func.lower(UserModel.username) == normalized).first()
        return self._to_entity(row) if row else None

    def get_by_id(self, user_id: int) -> Optional[User]:
        row = self._db.query(UserModel).filter(UserModel.id == user_id).first()
        return self._to_entity(row) if row else None

    def list_all(self) -> List[User]:
        rows = self._db.query(UserModel).order_by(UserModel.created_at.asc()).all()
        return [self._to_entity(r) for r in rows]

    def create(self, user: User) -> User:
        row = UserModel(
            username=user.username,
            full_name=user.full_name,
            password_hash=user.password_hash,
            role=user.role.value,
            is_active=user.is_active,
            created_at=user.created_at,
        )
        self._db.add(row)
        self._db.commit()
        self._db.refresh(row)
        return self._to_entity(row)

    def set_active(self, user_id: int, is_active: bool) -> Optional[User]:
        row = self._db.query(UserModel).filter(UserModel.id == user_id).first()
        if not row:
            return None
        row.is_active = is_active
        self._db.commit()
        self._db.refresh(row)
        return self._to_entity(row)

    def is_last_active_admin(self, user_id: int) -> bool:
        admins = [
            uid for (uid,) in self._db.query(UserModel.id).filter(
                UserModel.role == UserRole.ADMIN.value, UserModel.is_active.is_(True)
            )
        ]
        return admins == [user_id]

    def update_password(self, user_id: int, password_hash: str) -> Optional[User]:
        row = self._db.query(UserModel).filter(UserModel.id == user_id).first()
        if not row:
            return None
        row.password_hash = password_hash
        row.token_version += 1
        self._db.commit()
        self._db.refresh(row)
        return self._to_entity(row)


class SqlAlchemyAccountRepository(IAccountRepository):
    def __init__(self, db: Session) -> None:
        self._db = db

    @staticmethod
    def _to_entity(row: NequiAccountModel) -> NequiAccount:
        return NequiAccount(
            id=row.id,
            alias=row.alias,
            phone_number=row.phone_number,
            device_label=row.device_label,
            is_active=row.is_active,
            created_at=row.created_at,
        )

    def get_by_id(self, account_id: int) -> Optional[NequiAccount]:
        row = self._db.query(NequiAccountModel).filter(NequiAccountModel.id == account_id).first()
        return self._to_entity(row) if row else None

    def get_by_alias(self, alias: str) -> Optional[NequiAccount]:
        row = self._db.query(NequiAccountModel).filter(NequiAccountModel.alias == alias).first()
        return self._to_entity(row) if row else None

    def list_all(self) -> List[NequiAccount]:
        rows = self._db.query(NequiAccountModel).order_by(NequiAccountModel.created_at.asc()).all()
        return [self._to_entity(r) for r in rows]

    def create(self, account: NequiAccount) -> NequiAccount:
        row = NequiAccountModel(
            alias=account.alias,
            phone_number=account.phone_number,
            device_label=account.device_label,
            is_active=account.is_active,
            created_at=account.created_at,
        )
        self._db.add(row)
        self._db.commit()
        self._db.refresh(row)
        return self._to_entity(row)

    def set_active(self, account_id: int, is_active: bool) -> Optional[NequiAccount]:
        row = self._db.query(NequiAccountModel).filter(NequiAccountModel.id == account_id).first()
        if not row:
            return None
        row.is_active = is_active
        self._db.commit()
        self._db.refresh(row)
        return self._to_entity(row)


# Los pagos de prueba de versiones anteriores siguen guardados, pero no cuentan. Se conservan
# en los informes los que absorbieron un aviso real (tienen otro canal confirmado).
_IS_PAYMENT = or_(
    DepositTransactionModel.source != DepositSource.MANUAL_TEST.value,
    DepositTransactionModel.confirmed_channels.notin_(["", DepositSource.MANUAL_TEST.value]),
)


def _audit_row(log: AuditLog) -> AuditLogModel:
    return AuditLogModel(
        actor_username=log.actor_username,
        action=log.action,
        details=log.details,
        ip_address=log.ip_address,
        created_at=log.created_at,
    )


class SqlAlchemyTransactionRepository(ITransactionRepository):
    def __init__(self, db: Session) -> None:
        self._db = db

    @staticmethod
    def _to_entity(row: DepositTransactionModel) -> DepositTransaction:
        return DepositTransaction(
            id=row.id,
            idempotency_hash=row.idempotency_hash,
            account_id=row.account_id,
            account_alias=row.account_alias,
            sender_name=row.sender_name,
            amount_cop=Decimal(row.amount_cop),
            amount_words=row.amount_words,
            raw_notification=row.raw_notification,
            source=DepositSource(row.source),
            audio_filename=row.audio_filename,
            captured_at=row.captured_at,
            received_at=row.received_at,
            confirmed_channels=row.confirmed_channels or row.source,
            provider=row.provider,
        )

    def notice_exists(self, notice_hash: str) -> bool:
        return (
            self._db.query(DepositNoticeModel.id)
            .filter(DepositNoticeModel.notice_hash == notice_hash)
            .first()
            is not None
        )

    def find_by_reference(
        self,
        account_id: int,
        amount_cop: Decimal,
        reference_code: str,
        start_utc: datetime,
        end_utc: datetime,
        provider: str = PROVIDER_NEQUI,
    ) -> Optional[DepositTransaction]:
        row = (
            self._db.query(DepositTransactionModel)
            .join(DepositNoticeModel, DepositNoticeModel.transaction_id == DepositTransactionModel.id)
            .filter(
                DepositNoticeModel.account_id == account_id,
                DepositNoticeModel.reference_code == reference_code,
                DepositNoticeModel.captured_at >= start_utc,
                DepositNoticeModel.captured_at <= end_utc,
                DepositTransactionModel.amount_cop == amount_cop,
                DepositTransactionModel.provider == provider,
                _IS_PAYMENT,
            )
            .order_by(DepositTransactionModel.id.asc())
            .first()
        )
        return self._to_entity(row) if row else None

    def list_candidates_for_dedup(
        self,
        account_id: int,
        amount_cop: Decimal,
        start_utc: datetime,
        end_utc: datetime,
        without_reference: bool = False,
        provider: str = PROVIDER_NEQUI,
    ) -> List[DepositTransaction]:
        query = (
            self._db.query(DepositTransactionModel)
            .filter(
                _IS_PAYMENT,
                DepositTransactionModel.account_id == account_id,
                DepositTransactionModel.amount_cop == amount_cop,
                DepositTransactionModel.provider == provider,
                DepositTransactionModel.captured_at >= start_utc,
                DepositTransactionModel.captured_at <= end_utc,
            )
            .order_by(DepositTransactionModel.captured_at.desc())
        )
        if without_reference:
            query = query.filter(
                ~self._db.query(DepositNoticeModel.id)
                .filter(
                    DepositNoticeModel.transaction_id == DepositTransactionModel.id,
                    DepositNoticeModel.reference_code.isnot(None),
                )
                .exists()
            )
        return [self._to_entity(r) for r in query.all()]

    @staticmethod
    def _notice_row(notice: DepositNotice, tx_id: int) -> DepositNoticeModel:
        return DepositNoticeModel(
            notice_hash=notice.notice_hash,
            transaction_id=tx_id,
            account_id=notice.account_id,
            source=notice.source.value,
            sender_name=notice.sender_name,
            raw_notification=notice.raw_notification,
            reference_code=notice.reference_code,
            captured_at=notice.captured_at,
        )

    @contextmanager
    def _commit_with_notice(self, notice: DepositNotice) -> Iterator[None]:
        try:
            yield
            self._db.commit()
        except IntegrityError as exc:
            # Otro proceso guardó el mismo aviso entre la consulta y este commit
            self._db.rollback()
            if self.notice_exists(notice.notice_hash):
                raise DuplicateTransactionError(notice.notice_hash) from exc
            raise

    def link_notice(self, tx_id: int, notice: DepositNotice, audit: AuditLog) -> None:
        row = self._db.query(DepositTransactionModel).filter(DepositTransactionModel.id == tx_id).one()
        row.confirmed_channels = merge_confirmed_channels(
            row.confirmed_channels, DepositSource(row.source), notice.source
        )
        with self._commit_with_notice(notice):
            self._db.add(self._notice_row(notice, tx_id))
            self._db.add(_audit_row(audit))

    def register_deposit(
        self, tx: DepositTransaction, notice: DepositNotice, audit: AuditLog
    ) -> DepositTransaction:
        row = DepositTransactionModel(
            idempotency_hash=tx.idempotency_hash,
            account_id=tx.account_id,
            account_alias=tx.account_alias,
            sender_name=tx.sender_name,
            amount_cop=tx.amount_cop,
            amount_words=tx.amount_words,
            raw_notification=tx.raw_notification,
            source=tx.source.value,
            confirmed_channels=tx.confirmed_channels.strip() or tx.source.value,
            provider=tx.provider,
            audio_filename=tx.audio_filename,
            captured_at=tx.captured_at,
            received_at=tx.received_at,
        )
        with self._commit_with_notice(notice):
            self._db.add(row)
            self._db.flush()
            self._db.add(self._notice_row(notice, row.id))
            self._db.add(_audit_row(audit))
        self._db.refresh(row)
        return self._to_entity(row)

    def set_audio_filename(self, tx_id: int, audio_filename: str) -> Optional[DepositTransaction]:
        row = self._db.query(DepositTransactionModel).filter(DepositTransactionModel.id == tx_id).first()
        if not row:
            return None
        row.audio_filename = audio_filename
        self._db.commit()
        self._db.refresh(row)
        return self._to_entity(row)

    @staticmethod
    def _local_range_to_utc(start_date: date, end_date: date) -> Tuple[datetime, datetime]:
        local_tz = datetime.now().astimezone().tzinfo or timezone(timedelta(hours=-5))
        start_local = datetime.combine(start_date, time.min, tzinfo=local_tz)
        end_local = datetime.combine(end_date, time.max, tzinfo=local_tz)
        return (
            start_local.astimezone(timezone.utc).replace(tzinfo=None),
            end_local.astimezone(timezone.utc).replace(tzinfo=None),
        )

    def list_for_date(self, target_date: date, limit: Optional[int] = None) -> List[DepositTransaction]:
        start_dt, end_dt = self._local_range_to_utc(target_date, target_date)
        rows = (
            self._db.query(DepositTransactionModel)
            .filter(
                _IS_PAYMENT,
                DepositTransactionModel.captured_at >= start_dt,
                DepositTransactionModel.captured_at <= end_dt,
            )
            .order_by(DepositTransactionModel.captured_at.desc())
            .limit(limit)
            .all()
        )
        return [self._to_entity(r) for r in rows]

    def list_by_range(
        self,
        start_date: date,
        end_date: date,
        account_id: Optional[int] = None,
    ) -> List[DepositTransaction]:
        start_dt, end_dt = self._local_range_to_utc(start_date, end_date)
        query = self._db.query(DepositTransactionModel).filter(
            _IS_PAYMENT,
            DepositTransactionModel.captured_at >= start_dt,
            DepositTransactionModel.captured_at <= end_dt,
        )
        if account_id is not None:
            query = query.filter(DepositTransactionModel.account_id == account_id)
        rows = query.order_by(DepositTransactionModel.captured_at.desc()).all()
        return [self._to_entity(r) for r in rows]

    def get_daily_summary(self, target_date: date) -> Tuple[int, str]:
        start_dt, end_dt = self._local_range_to_utc(target_date, target_date)
        count, total = (
            self._db.query(
                func.count(DepositTransactionModel.id),
                func.coalesce(func.sum(DepositTransactionModel.amount_cop), 0),
            )
            .filter(
                _IS_PAYMENT,
                DepositTransactionModel.captured_at >= start_dt,
                DepositTransactionModel.captured_at <= end_dt,
            )
            .one()
        )
        return int(count or 0), f"{Decimal(total):.2f}"


class SqlAlchemyAuditRepository(IAuditRepository):
    def __init__(self, db: Session) -> None:
        self._db = db

    def record(self, log: AuditLog) -> AuditLog:
        row = _audit_row(log)
        self._db.add(row)
        self._db.commit()
        self._db.refresh(row)
        return AuditLog(
            id=row.id,
            actor_username=row.actor_username,
            action=row.action,
            details=row.details,
            ip_address=row.ip_address,
            created_at=row.created_at,
        )

    def list_recent(self, limit: int = 100) -> List[AuditLog]:
        rows = (
            self._db.query(AuditLogModel)
            .order_by(AuditLogModel.created_at.desc())
            .limit(limit)
            .all()
        )
        return [
            AuditLog(
                id=r.id,
                actor_username=r.actor_username,
                action=r.action,
                details=r.details,
                ip_address=r.ip_address,
                created_at=r.created_at,
            )
            for r in rows
        ]


class SqlAlchemyConfigRepository(IConfigRepository):
    def __init__(self, db: Session) -> None:
        self._db = db

    def get_settings(self) -> ServerSettings:
        row = self._db.query(SystemConfigModel).filter(SystemConfigModel.id == 1).first()
        if not row:
            row = SystemConfigModel(
                id=1,
                api_token=secrets.token_urlsafe(32),
                server_port=settings.SERVER_PORT,
                tts_enabled=True,
                tts_voice=settings.TTS_VOICE,
                github_repo="tu-usuario/nequipos",
                auto_update_enabled=True,
                kiosk_autologin_enabled=False,
                email_enabled=False,
                email_imap_host="imap.gmail.com",
                email_imap_port=993,
                email_username="",
                email_password="",
                email_account_alias="Caja Principal",
                email_poll_seconds=25,
                email_folder="INBOX",
                email_last_uid=0,
                updated_at=datetime.utcnow(),
            )
            self._db.add(row)
            self._db.commit()
            self._db.refresh(row)
        return ServerSettings(
            api_token=row.api_token,
            server_port=row.server_port,
            tts_enabled=row.tts_enabled,
            tts_voice=row.tts_voice,
            github_repo=row.github_repo,
            auto_update_enabled=row.auto_update_enabled,
            cashier_can_view_totals=row.cashier_can_view_totals,
            kiosk_autologin_enabled=bool(row.kiosk_autologin_enabled),
            email_enabled=bool(row.email_enabled),
            email_imap_host=row.email_imap_host or "imap.gmail.com",
            email_imap_port=int(row.email_imap_port or 993),
            email_username=row.email_username or "",
            email_password=row.email_password or "",
            email_account_alias=row.email_account_alias or "Caja Principal",
            email_poll_seconds=int(row.email_poll_seconds or 25),
            email_folder=row.email_folder or "INBOX",
            email_last_uid=int(row.email_last_uid or 0),
            email_uidvalidity=row.email_uidvalidity or "",
            updated_at=row.updated_at,
        )

    def save_settings(self, new_settings: ServerSettings) -> ServerSettings:
        row = self._db.query(SystemConfigModel).filter(SystemConfigModel.id == 1).first()
        if not row:
            row = SystemConfigModel(id=1)
            self._db.add(row)
        row.api_token = new_settings.api_token
        row.server_port = new_settings.server_port
        row.tts_enabled = new_settings.tts_enabled
        row.tts_voice = new_settings.tts_voice
        row.github_repo = new_settings.github_repo
        row.auto_update_enabled = new_settings.auto_update_enabled
        row.cashier_can_view_totals = new_settings.cashier_can_view_totals
        row.kiosk_autologin_enabled = bool(new_settings.kiosk_autologin_enabled)
        row.email_enabled = bool(new_settings.email_enabled)
        row.email_imap_host = (new_settings.email_imap_host or "imap.gmail.com").strip()
        row.email_imap_port = int(new_settings.email_imap_port or 993)
        row.email_username = (new_settings.email_username or "").strip()
        row.email_password = new_settings.email_password or ""
        row.email_account_alias = (new_settings.email_account_alias or "Caja Principal").strip() or "Caja Principal"
        row.email_poll_seconds = max(15, int(new_settings.email_poll_seconds or 25))
        row.email_folder = (new_settings.email_folder or "INBOX").strip() or "INBOX"
        row.email_last_uid = int(new_settings.email_last_uid or 0)
        if row.email_last_uid == 0:
            row.email_uidvalidity = ""
        row.updated_at = datetime.utcnow()
        self._db.commit()
        self._db.refresh(row)
        return ServerSettings(
            api_token=row.api_token,
            server_port=row.server_port,
            tts_enabled=row.tts_enabled,
            tts_voice=row.tts_voice,
            github_repo=row.github_repo,
            auto_update_enabled=row.auto_update_enabled,
            cashier_can_view_totals=row.cashier_can_view_totals,
            kiosk_autologin_enabled=bool(row.kiosk_autologin_enabled),
            email_enabled=bool(row.email_enabled),
            email_imap_host=row.email_imap_host or "imap.gmail.com",
            email_imap_port=int(row.email_imap_port or 993),
            email_username=row.email_username or "",
            email_password=row.email_password or "",
            email_account_alias=row.email_account_alias or "Caja Principal",
            email_poll_seconds=int(row.email_poll_seconds or 25),
            email_folder=row.email_folder or "INBOX",
            email_last_uid=int(row.email_last_uid or 0),
            email_uidvalidity=row.email_uidvalidity or "",
            updated_at=row.updated_at,
        )

    def advance_email_cursor(self, read_with: ServerSettings, new_uid: int, uidvalidity: str) -> bool:
        updated = (
            self._db.query(SystemConfigModel)
            .filter(
                SystemConfigModel.id == 1,
                SystemConfigModel.email_imap_host == read_with.email_imap_host,
                SystemConfigModel.email_username == read_with.email_username,
                SystemConfigModel.email_folder == read_with.email_folder,
                SystemConfigModel.email_last_uid == read_with.email_last_uid,
            )
            .update({"email_last_uid": new_uid, "email_uidvalidity": uidvalidity})
        )
        self._db.commit()
        return updated == 1
