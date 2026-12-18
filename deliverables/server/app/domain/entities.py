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


@dataclass(frozen=True)
class User:
    id: Optional[int]
    username: str
    full_name: str
    password_hash: str
    role: UserRole
    is_active: bool = True
    created_at: datetime = field(default_factory=datetime.utcnow)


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
    email_enabled: bool = False
    email_imap_host: str = "imap.gmail.com"
    email_imap_port: int = 993
    email_username: str = ""
    email_password: str = ""
    email_account_alias: str = "Caja Principal"
    email_poll_seconds: int = 25
    email_folder: str = "INBOX"
    email_last_uid: int = 0
    updated_at: datetime = field(default_factory=datetime.utcnow)
