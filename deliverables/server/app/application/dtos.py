from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.domain.entities import PROVIDER_NEQUI, DepositSource, UserRole


class SetupStatusOut(BaseModel):
    requires_initial_setup: bool
    kiosk_autologin_enabled: bool = False


class SetupAdminIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    full_name: str = Field(min_length=2, max_length=128)
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)
    remember_me: bool = False


class KioskLoginIn(BaseModel):
    pos_code: Optional[str] = Field(default=None, max_length=64)
    pos_label: Optional[str] = Field(default=None, max_length=80)


class UserOut(BaseModel):
    id: int
    username: str
    full_name: str
    role: UserRole
    is_active: bool
    created_at: datetime


class AuthSessionOut(BaseModel):
    user: UserOut
    token: str


class CreateCashierIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    full_name: str = Field(min_length=2, max_length=128)
    password: str = Field(min_length=6, max_length=128)
    role: UserRole = UserRole.CAJERO


class ResetPasswordIn(BaseModel):
    new_password: str = Field(min_length=6, max_length=128)


class DeviceHeartbeatIn(BaseModel):
    device_id: str = Field(min_length=1, max_length=120)
    device_model: str = Field(default="Dispositivo Android", max_length=120)
    account_alias: str = Field(default="Caja Principal", max_length=80)
    app_version: str = Field(default="1.0.0", max_length=32)
    listener_enabled: bool = False
    listener_connected: bool = False
    battery_unrestricted: bool = False
    pending_queue_count: int = 0
    last_event_text: str = ""
    sms_capture_enabled: bool = False
    sms_permission_granted: bool = False
    # Opcionales: las versiones anteriores de la app no los envían
    nequi_installed: Optional[bool] = None
    nequi_enabled: Optional[bool] = None
    nequi_force_stopped: Optional[bool] = None
    nequi_battery_unrestricted: Optional[bool] = None
    power_save_mode: Optional[bool] = None
    data_saver_enabled: Optional[bool] = None
    is_charging: Optional[bool] = None
    nequi_push_suspected_asleep: Optional[bool] = None
    last_nequi_notification_at: Optional[str] = Field(default=None, max_length=40)


class AndroidDeviceOut(BaseModel):
    device_id: str
    device_model: str
    account_alias: str
    ip_address: str
    app_version: str
    listener_enabled: bool
    listener_connected: bool
    battery_unrestricted: bool
    pending_queue_count: int
    seconds_since_seen: int
    status_code: str
    status_label: str
    last_event_text: str
    sms_capture_enabled: bool = False
    sms_permission_granted: bool = False
    nequi_health_state: str = "unknown"
    health_warnings: List[str] = Field(default_factory=list)
    nequi_push_degraded: bool = False
    nequi_installed: Optional[bool] = None
    nequi_enabled: Optional[bool] = None
    nequi_force_stopped: Optional[bool] = None
    nequi_battery_unrestricted: Optional[bool] = None
    power_save_mode: Optional[bool] = None
    data_saver_enabled: Optional[bool] = None
    is_charging: Optional[bool] = None
    nequi_push_suspected_asleep: Optional[bool] = None
    last_nequi_notification_at: Optional[str] = None


class PosClientOut(BaseModel):
    sid: str
    ip: str
    agent: str
    connected_at: str


class DevicesOverviewOut(BaseModel):
    overall_state: str
    overall_text: str
    online_count: int
    listening_count: int
    nequi_health_state: str
    health_warnings: List[str]
    android_devices: List[AndroidDeviceOut]
    active_pos_clients: int
    pos_clients: List[PosClientOut]


class NequiAccountIn(BaseModel):
    alias: str = Field(min_length=2, max_length=80)
    phone_number: str = Field(min_length=10, max_length=20)
    device_label: str = Field(min_length=2, max_length=100)


class NequiAccountOut(BaseModel):
    id: int
    alias: str
    phone_number: str
    device_label: str
    is_active: bool
    created_at: datetime


class DepositIngestIn(BaseModel):
    account_alias: str = Field(min_length=1, max_length=80)
    sender_name: str = Field(min_length=1, max_length=160)
    amount_cop: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    raw_notification: str = Field(min_length=1, max_length=1000)
    captured_at: datetime
    source: DepositSource = DepositSource.ANDROID_NOTIFICATION
    provider: Literal["NEQUI", "DAVIPLATA"] = PROVIDER_NEQUI

    @field_validator("provider", mode="before")
    @classmethod
    def normalize_provider(cls, value: Any) -> Any:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("sender_name")
    @classmethod
    def sanitize_sender(cls, value: str) -> str:
        return " ".join(value.strip().split())


class DepositOut(BaseModel):
    id: int
    idempotency_hash: str
    account_id: int
    account_alias: str
    sender_name: str
    amount_cop: str
    amount_words: str
    tts_phrase: str
    audio_url: Optional[str]
    source: DepositSource
    provider: str = PROVIDER_NEQUI
    confirmed_channels: List[str] = Field(default_factory=list)
    is_test: bool = False
    tts_enabled: bool = True
    # El audio aún se está generando y llegará en el evento deposit_audio_ready
    tts_pending: bool = False
    captured_at: datetime
    received_at: datetime


class AccountMetricOut(BaseModel):
    account_alias: str
    count: int
    total_cop: str


class HourlyMetricOut(BaseModel):
    hour: int
    count: int
    total_cop: str


class ProviderMetricOut(BaseModel):
    provider: str
    count: int
    total_cop: str


class DailyMetricsOut(BaseModel):
    sales_total_cop: str
    deposit_count: int
    average_ticket_cop: str
    max_deposit_cop: str
    min_deposit_cop: str
    last_deposit_at: Optional[datetime]
    by_account: List[AccountMetricOut]
    by_provider: List[ProviderMetricOut]
    # Un pago confirmado por varios canales cuenta en cada uno: la suma puede superar deposit_count
    by_channel: Dict[str, int]
    # Hora local del servidor, solo horas con movimiento
    hourly_totals: List[HourlyMetricOut]


class DailyDepositsOut(BaseModel):
    date: date
    count: int
    total_cop: Optional[str] = None
    metrics: Optional[DailyMetricsOut] = None
    items: List[DepositOut]


class ServerConfigOut(BaseModel):
    app_version: str
    lan_ip: str
    server_port: int
    api_token: str
    pos_client_code: str
    tts_enabled: bool
    tts_voice: str
    github_repo: str
    auto_update_enabled: bool
    cashier_can_view_totals: bool
    kiosk_autologin_enabled: bool = False
    active_pos_clients: int
    updated_at: datetime


class UpdateConfigIn(BaseModel):
    tts_enabled: Optional[bool] = None
    tts_voice: Optional[str] = Field(default=None, min_length=3, max_length=64)
    server_port: Optional[int] = Field(default=None, ge=1024, le=65535)
    github_repo: Optional[str] = Field(default=None, min_length=3, max_length=200)
    auto_update_enabled: Optional[bool] = None


class DisplaySettings(BaseModel):
    cashier_can_view_totals: bool
    kiosk_autologin_enabled: Optional[bool] = None


class VoiceOptionOut(BaseModel):
    id: str
    label: str
    accent: str
    gender: str
    provider: str


class QrConfigOut(BaseModel):
    qr_payload_json: str
    qr_image_base64: str
    lan_ip: str
    server_port: int


class UpdateCheckOut(BaseModel):
    status: str
    current_version: str
    latest_version: str
    update_available: bool
    message: str
    release_notes: str
    server_download_url: Optional[str] = None
    client_download_url: Optional[str] = None
    sha256_sums_url: Optional[str] = None


class UpdateInstallOut(BaseModel):
    status: str
    message: str
    target_version: str


class EmailConfigOut(BaseModel):
    email_enabled: bool
    email_imap_host: str
    email_imap_port: int
    email_username: str
    email_password_configured: bool
    email_account_alias: str
    email_poll_seconds: int
    email_folder: str
    email_last_uid: int
    runtime_state: str
    runtime_message: str
    last_checked_at: Optional[str] = None
    captured_count: int = 0
    dedup_count: int = 0


class UpdateEmailConfigIn(BaseModel):
    email_enabled: Optional[bool] = None
    email_imap_host: Optional[str] = Field(default=None, min_length=3, max_length=160)
    email_imap_port: Optional[int] = Field(default=None, ge=1, le=65535)
    email_username: Optional[str] = Field(default=None, max_length=160)
    email_password: Optional[str] = Field(default=None, max_length=255)
    clear_password: bool = False
    email_account_alias: Optional[str] = Field(default=None, min_length=1, max_length=80)
    email_poll_seconds: Optional[int] = Field(default=None, ge=15, le=600)
    email_folder: Optional[str] = Field(default=None, min_length=1, max_length=80)
    reset_cursor: bool = False


class EmailTestResultOut(BaseModel):
    ok: bool
    message: str

