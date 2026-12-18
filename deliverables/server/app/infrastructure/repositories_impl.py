from __future__ import annotations

import secrets
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import List, Optional, Tuple

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.domain.entities import (
    AuditLog,
    DepositSource,
    DepositTransaction,
    NequiAccount,
    ServerSettings,
    User,
    UserRole,
)
from app.domain.repositories import (
    IAccountRepository,
    IAuditRepository,
    IConfigRepository,
    ITransactionRepository,
    IUserRepository,
)
from app.infrastructure.config import settings
from app.infrastructure.database import (
    AuditLogModel,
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

    def update_password(self, user_id: int, password_hash: str) -> Optional[User]:
        row = self._db.query(UserModel).filter(UserModel.id == user_id).first()
        if not row:
            return None
        row.password_hash = password_hash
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
        )

    def exists_by_hash(self, idempotency_hash: str) -> bool:
        return (
            self._db.query(DepositTransactionModel.id)
            .filter(DepositTransactionModel.idempotency_hash == idempotency_hash)
            .first()
            is not None
        )

    def get_by_hash(self, idempotency_hash: str) -> Optional[DepositTransaction]:
        row = (
            self._db.query(DepositTransactionModel)
            .filter(DepositTransactionModel.idempotency_hash == idempotency_hash)
            .first()
        )
        return self._to_entity(row) if row else None

    def list_candidates_for_dedup(
        self,
        account_id: int,
        amount_cop: Decimal,
        start_utc: datetime,
        end_utc: datetime,
    ) -> List[DepositTransaction]:
        rows = (
            self._db.query(DepositTransactionModel)
            .filter(
                DepositTransactionModel.account_id == account_id,
                DepositTransactionModel.amount_cop == amount_cop,
                DepositTransactionModel.captured_at >= start_utc,
                DepositTransactionModel.captured_at <= end_utc,
            )
            .order_by(DepositTransactionModel.captured_at.desc())
            .limit(20)
            .all()
        )
        return [self._to_entity(r) for r in rows]

    def append_confirmed_channel(self, tx_id: int, channel: str) -> Optional[DepositTransaction]:
        row = (
            self._db.query(DepositTransactionModel)
            .filter(DepositTransactionModel.id == tx_id)
            .first()
        )
        if not row:
            return None
        existing = [c.strip() for c in (row.confirmed_channels or row.source).split(",") if c.strip()]
        if channel not in existing:
            existing.append(channel)
            row.confirmed_channels = ",".join(existing)
            self._db.commit()
            self._db.refresh(row)
        return self._to_entity(row)

    def create(self, tx: DepositTransaction) -> DepositTransaction:
        channels = tx.confirmed_channels.strip() if tx.confirmed_channels else tx.source.value
        row = DepositTransactionModel(
            idempotency_hash=tx.idempotency_hash,
            account_id=tx.account_id,
            account_alias=tx.account_alias,
            sender_name=tx.sender_name,
            amount_cop=tx.amount_cop,
            amount_words=tx.amount_words,
            raw_notification=tx.raw_notification,
            source=tx.source.value,
            confirmed_channels=channels,
            audio_filename=tx.audio_filename,
            captured_at=tx.captured_at,
            received_at=tx.received_at,
        )
        self._db.add(row)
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

    def list_for_date(self, target_date: date) -> List[DepositTransaction]:
        start_dt, end_dt = self._local_range_to_utc(target_date, target_date)
        rows = (
            self._db.query(DepositTransactionModel)
            .filter(
                DepositTransactionModel.captured_at >= start_dt,
                DepositTransactionModel.captured_at <= end_dt,
            )
            .order_by(DepositTransactionModel.captured_at.desc())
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
        row = AuditLogModel(
            actor_username=log.actor_username,
            action=log.action,
            details=log.details,
            ip_address=log.ip_address,
            created_at=log.created_at,
        )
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
            email_enabled=bool(row.email_enabled),
            email_imap_host=row.email_imap_host or "imap.gmail.com",
            email_imap_port=int(row.email_imap_port or 993),
            email_username=row.email_username or "",
            email_password=row.email_password or "",
            email_account_alias=row.email_account_alias or "Caja Principal",
            email_poll_seconds=int(row.email_poll_seconds or 25),
            email_folder=row.email_folder or "INBOX",
            email_last_uid=int(row.email_last_uid or 0),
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
        row.email_enabled = bool(new_settings.email_enabled)
        row.email_imap_host = (new_settings.email_imap_host or "imap.gmail.com").strip()
        row.email_imap_port = int(new_settings.email_imap_port or 993)
        row.email_username = (new_settings.email_username or "").strip()
        row.email_password = new_settings.email_password or ""
        row.email_account_alias = (new_settings.email_account_alias or "Caja Principal").strip() or "Caja Principal"
        row.email_poll_seconds = max(15, int(new_settings.email_poll_seconds or 25))
        row.email_folder = (new_settings.email_folder or "INBOX").strip() or "INBOX"
        row.email_last_uid = max(0, int(new_settings.email_last_uid or 0))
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
            email_enabled=bool(row.email_enabled),
            email_imap_host=row.email_imap_host or "imap.gmail.com",
            email_imap_port=int(row.email_imap_port or 993),
            email_username=row.email_username or "",
            email_password=row.email_password or "",
            email_account_alias=row.email_account_alias or "Caja Principal",
            email_poll_seconds=int(row.email_poll_seconds or 25),
            email_folder=row.email_folder or "INBOX",
            email_last_uid=int(row.email_last_uid or 0),
            updated_at=row.updated_at,
        )
