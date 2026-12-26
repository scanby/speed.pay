from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Generator

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Session, relationship, sessionmaker

from app.domain.entities import DepositSource
from app.domain.services import compute_idempotency_hash, extract_reference_code
from app.infrastructure.config import logger, settings


def _ensure_sqlite_dir() -> None:
    if settings.DATABASE_URL.startswith("sqlite:///"):
        db_path = settings.DATABASE_URL.replace("sqlite:///", "", 1)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)


_ensure_sqlite_dir()

engine = create_engine(
    settings.DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 15},
    pool_pre_ping=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_wal_pragmas(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    cursor.execute("PRAGMA busy_timeout=5000;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.execute("PRAGMA temp_store=MEMORY;")
    cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


class UserModel(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    full_name = Column(String(128), nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(16), nullable=False, default="CAJERO")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    token_version = Column(Integer, nullable=False, default=1, server_default="1")


class NequiAccountModel(Base):
    __tablename__ = "nequi_accounts"

    id = Column(Integer, primary_key=True, autoincrement=True)
    alias = Column(String(80), unique=True, nullable=False, index=True)
    phone_number = Column(String(20), nullable=False)
    device_label = Column(String(100), nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    transactions = relationship("DepositTransactionModel", back_populates="account")


class DepositTransactionModel(Base):
    __tablename__ = "deposit_transactions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    idempotency_hash = Column(String(64), unique=True, nullable=False, index=True)
    account_id = Column(Integer, ForeignKey("nequi_accounts.id", ondelete="RESTRICT"), nullable=False)
    account_alias = Column(String(80), nullable=False)
    sender_name = Column(String(160), nullable=False)
    amount_cop = Column(Numeric(14, 2), nullable=False)
    amount_words = Column(String(255), nullable=False)
    raw_notification = Column(Text, nullable=False)
    source = Column(String(32), nullable=False, default="ANDROID_NOTIFICATION")
    confirmed_channels = Column(String(120), nullable=False, default="")
    provider = Column(String(24), nullable=False, default="NEQUI", server_default="NEQUI")
    audio_filename = Column(String(128), nullable=True)
    captured_at = Column(DateTime, nullable=False, index=True)
    received_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    account = relationship("NequiAccountModel", back_populates="transactions")

    __table_args__ = (
        Index("ix_deposit_captured_account", "captured_at", "account_id"),
        Index("ix_deposit_account_amount_captured", "account_id", "amount_cop", "captured_at"),
    )


class DepositNoticeModel(Base):
    """Cada aviso recibido, para reconocer su reenvío aunque se haya vinculado a otro pago."""

    __tablename__ = "deposit_notices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    notice_hash = Column(String(64), unique=True, nullable=False, index=True)
    transaction_id = Column(Integer, ForeignKey("deposit_transactions.id", ondelete="CASCADE"), nullable=False, index=True)
    account_id = Column(Integer, nullable=False)
    source = Column(String(32), nullable=False)
    sender_name = Column(String(160), nullable=False)
    raw_notification = Column(Text, nullable=False)
    reference_code = Column(String(24), nullable=True)
    captured_at = Column(DateTime, nullable=False)
    received_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("ix_notice_reference", "account_id", "reference_code"),
    )


class AuditLogModel(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    actor_username = Column(String(64), nullable=False, index=True)
    action = Column(String(80), nullable=False)
    details = Column(Text, nullable=False)
    ip_address = Column(String(45), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)


class SystemConfigModel(Base):
    __tablename__ = "system_config"

    id = Column(Integer, primary_key=True)
    api_token = Column(String(128), nullable=False)
    server_port = Column(Integer, nullable=False, default=8000)
    tts_enabled = Column(Boolean, nullable=False, default=True)
    tts_voice = Column(String(64), nullable=False, default="es-CO-SalomeNeural")
    github_repo = Column(String(160), nullable=False, default="tu-usuario/nequipos")
    auto_update_enabled = Column(Boolean, nullable=False, default=True)
    cashier_can_view_totals = Column(Boolean, nullable=False, default=True, server_default="1")
    kiosk_autologin_enabled = Column(Boolean, nullable=False, default=False, server_default="0")
    email_enabled = Column(Boolean, nullable=False, default=False)
    email_imap_host = Column(String(160), nullable=False, default="imap.gmail.com")
    email_imap_port = Column(Integer, nullable=False, default=993)
    email_username = Column(String(160), nullable=False, default="")
    email_password = Column(String(255), nullable=False, default="")
    email_account_alias = Column(String(80), nullable=False, default="Caja Principal")
    email_poll_seconds = Column(Integer, nullable=False, default=25)
    email_folder = Column(String(80), nullable=False, default="INBOX")
    email_last_uid = Column(Integer, nullable=False, default=0)
    email_uidvalidity = Column(String(20), nullable=False, default="", server_default="")
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


def init_database() -> None:
    Base.metadata.create_all(bind=engine)
    # Migración ligera para bases existentes sin perder datos
    with engine.begin() as conn:
        cols = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(system_config);").fetchall()]
        if "github_repo" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE system_config ADD COLUMN github_repo VARCHAR(160) NOT NULL DEFAULT 'tu-usuario/nequipos';"
            )
        if "auto_update_enabled" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE system_config ADD COLUMN auto_update_enabled BOOLEAN NOT NULL DEFAULT 1;"
            )
        if "cashier_can_view_totals" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE system_config ADD COLUMN cashier_can_view_totals BOOLEAN NOT NULL DEFAULT 1;"
            )
        if "kiosk_autologin_enabled" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE system_config ADD COLUMN kiosk_autologin_enabled BOOLEAN NOT NULL DEFAULT 0;"
            )
        email_migrations = {
            "email_enabled": "BOOLEAN NOT NULL DEFAULT 0",
            "email_imap_host": "VARCHAR(160) NOT NULL DEFAULT 'imap.gmail.com'",
            "email_imap_port": "INTEGER NOT NULL DEFAULT 993",
            "email_username": "VARCHAR(160) NOT NULL DEFAULT ''",
            "email_password": "VARCHAR(255) NOT NULL DEFAULT ''",
            "email_account_alias": "VARCHAR(80) NOT NULL DEFAULT 'Caja Principal'",
            "email_poll_seconds": "INTEGER NOT NULL DEFAULT 25",
            "email_folder": "VARCHAR(80) NOT NULL DEFAULT 'INBOX'",
            "email_last_uid": "INTEGER NOT NULL DEFAULT 0",
            "email_uidvalidity": "VARCHAR(20) NOT NULL DEFAULT ''",
        }
        for col_name, col_def in email_migrations.items():
            if col_name not in cols:
                conn.exec_driver_sql(
                    f"ALTER TABLE system_config ADD COLUMN {col_name} {col_def};"
                )
        user_cols = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(users);").fetchall()]
        if "token_version" not in user_cols:
            conn.exec_driver_sql("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1;")
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_deposit_account_amount_captured "
            "ON deposit_transactions (account_id, amount_cop, captured_at);"
        )
        tx_cols = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(deposit_transactions);").fetchall()]
        if "confirmed_channels" not in tx_cols:
            conn.exec_driver_sql(
                "ALTER TABLE deposit_transactions ADD COLUMN confirmed_channels VARCHAR(120) NOT NULL DEFAULT '';"
            )
            conn.exec_driver_sql(
                "UPDATE deposit_transactions SET confirmed_channels = source WHERE confirmed_channels = '';"
            )
        if "provider" not in tx_cols:
            conn.exec_driver_sql(
                "ALTER TABLE deposit_transactions ADD COLUMN provider VARCHAR(24) NOT NULL DEFAULT 'NEQUI';"
            )
    _backfill_notices()
    logger.info("Base de datos SQLite inicializada en modo WAL.")


def _backfill_notices() -> None:
    """Crea el aviso de los pagos guardados antes de existir deposit_notices. No modifica los pagos."""
    with Session(engine) as session:
        pending = (
            session.query(DepositTransactionModel)
            .outerjoin(DepositNoticeModel, DepositNoticeModel.transaction_id == DepositTransactionModel.id)
            .filter(DepositNoticeModel.id.is_(None))
            .all()
        )
        seen = {h for (h,) in session.query(DepositNoticeModel.notice_hash)} if pending else set()
        for tx in pending:
            notice_hash = compute_idempotency_hash(
                account_id=tx.account_id,
                source=DepositSource(tx.source),
                sender_name=tx.sender_name,
                amount_cop=Decimal(tx.amount_cop),
                captured_at=tx.captured_at,
                raw_notification=tx.raw_notification,
                provider=tx.provider,
            )
            if notice_hash in seen:
                continue
            seen.add(notice_hash)
            session.add(
                DepositNoticeModel(
                    notice_hash=notice_hash,
                    transaction_id=tx.id,
                    account_id=tx.account_id,
                    source=tx.source,
                    sender_name=tx.sender_name,
                    raw_notification=tx.raw_notification,
                    reference_code=extract_reference_code(tx.raw_notification),
                    captured_at=tx.captured_at,
                    received_at=tx.received_at,
                )
            )
        session.commit()


def get_db_session() -> Generator[Session, None, None]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
