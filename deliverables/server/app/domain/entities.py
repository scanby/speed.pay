from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Optional


class UserRole(str, Enum):
    ADMIN = "ADMIN"
    CAJERO = "CAJERO"


class DepositSource(str, Enum):
    ANDROID_NOTIFICATION = "ANDROID_NOTIFICATION"
    ANDROID_SMS = "ANDROID_SMS"
    EMAIL_IMAP = "EMAIL_IMAP"
    MANUAL_TEST = "MANUAL_TEST"


# Billeteras admitidas
PROVIDER_NEQUI = "NEQUI"
PROVIDER_DAVIPLATA = "DAVIPLATA"


@dataclass(frozen=True)
class User:
    id: Optional[int]
    username: str
    full_name: str
    password_hash: str
    role: UserRole
    is_active: bool = True
    created_at: datetime = field(default_factory=datetime.utcnow)
    # Cambia con la contraseña: las sesiones firmadas con otra versión dejan de valer
    token_version: int = 1


@dataclass(frozen=True)
class NequiAccount:
    id: Optional[int]
    alias: str
    phone_number: str
    device_label: str
    is_active: bool = True
    created_at: datetime = field(default_factory=datetime.utcnow)


@dataclass(frozen=True)
class DepositTransaction:
    id: Optional[int]
    idempotency_hash: str
    account_id: int
    account_alias: str
    sender_name: str
    amount_cop: Decimal
    amount_words: str
    raw_notification: str
    source: DepositSource
    audio_filename: Optional[str]
    captured_at: datetime
    received_at: datetime = field(default_factory=datetime.utcnow)
    confirmed_channels: str = ""
    provider: str = PROVIDER_NEQUI


@dataclass(frozen=True)
class DepositNotice:
    """Un aviso recibido (push, SMS o correo). Varios avisos pueden ser del mismo pago."""

    notice_hash: str
    account_id: int
    source: DepositSource
    sender_name: str
    amount_cop: Decimal
    raw_notification: str
    captured_at: datetime
    reference_code: Optional[str] = None
    provider: str = PROVIDER_NEQUI


@dataclass(frozen=True)
class AuditLog:
    id: Optional[int]
    actor_username: str
    action: str
    details: str
    ip_address: str
    created_at: datetime = field(default_factory=datetime.utcnow)


@dataclass(frozen=True)
class ServerSettings:
    api_token: str
    server_port: int
    tts_enabled: bool
    tts_voice: str
    github_repo: str = "tu-usuario/nequipos"
    auto_update_enabled: bool = True
    cashier_can_view_totals: bool = True
    kiosk_autologin_enabled: bool = False
    email_enabled: bool = False
    email_imap_host: str = "imap.gmail.com"
    email_imap_port: int = 993
    email_username: str = ""
    email_password: str = ""
    email_account_alias: str = "Caja Principal"
    email_poll_seconds: int = 25
    email_folder: str = "INBOX"
    email_last_uid: int = 0
    email_uidvalidity: str = ""
    updated_at: datetime = field(default_factory=datetime.utcnow)
