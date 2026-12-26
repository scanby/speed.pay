from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple


# Tiempo que se espera la notificación push de un pago que llegó antes por SMS o correo.
PUSH_GRACE_SECONDS = 60
# Un aviso más viejo que esto es atraso (correo o cola), no una señal de cómo está Nequi ahora.
_RECENT_PAYMENT_SECONDS = 300


@dataclass(frozen=True)
class NequiTelemetry:
    """Lo que el teléfono sabe de la app Nequi. None: no lo informa o no lo puede averiguar."""

    nequi_installed: Optional[bool] = None
    nequi_enabled: Optional[bool] = None
    nequi_force_stopped: Optional[bool] = None
    nequi_battery_unrestricted: Optional[bool] = None
    power_save_mode: Optional[bool] = None
    data_saver_enabled: Optional[bool] = None
    is_charging: Optional[bool] = None
    nequi_push_suspected_asleep: Optional[bool] = None
    last_nequi_notification_at: Optional[str] = None


@dataclass
class LinkedAndroidDevice:
    device_id: str
    device_model: str
    account_alias: str
    ip_address: str
    app_version: str
    listener_enabled: bool
    listener_connected: bool
    battery_unrestricted: bool
    pending_queue_count: int
    last_seen_utc: datetime
    last_event_text: str = ""
    sms_capture_enabled: bool = False
    sms_permission_granted: bool = False
    telemetry: NequiTelemetry = NequiTelemetry()
    # Desde cuándo falta la notificación push de un pago visto por otro canal
    push_missing_since: Optional[datetime] = None

    def is_push_degraded(self, now_utc: Optional[datetime] = None) -> bool:
        if self.telemetry.nequi_push_suspected_asleep:
            return True
        if self.push_missing_since is None:
            return False
        elapsed = ((now_utc or datetime.utcnow()) - self.push_missing_since).total_seconds()
        return elapsed >= PUSH_GRACE_SECONDS

    def nequi_health(
        self, timeout_seconds: int = 90, now_utc: Optional[datetime] = None
    ) -> Tuple[str, List[str]]:
        """Estado de Nequi en el teléfono ("optimal", "warning", "critical", "unknown") y sus avisos."""
        if not self.is_online(timeout_seconds, now_utc):
            return "unknown", []
        t = self.telemetry
        critical: List[str] = []
        if t.nequi_installed is False:
            critical.append("Nequi no está instalado en el teléfono.")
        elif t.nequi_enabled is False:
            critical.append("Nequi está deshabilitado en el teléfono: habilítalo en Ajustes > Aplicaciones.")
        elif t.nequi_force_stopped:
            critical.append("Nequi está detenido y no recibirá avisos: ábrelo una vez en el teléfono.")

        warnings: List[str] = []
        if self.is_push_degraded(now_utc):
            warnings.append(
                "Llegó un pago por SMS o correo sin la notificación de Nequi: "
                "puede estar suspendido. Ábrelo en el teléfono."
            )
        if t.nequi_battery_unrestricted is False:
            warnings.append("Nequi tiene restricción de batería: ponlo en «Sin restricciones».")
        if t.power_save_mode:
            warnings.append("El teléfono tiene activo el ahorro de batería: los avisos pueden retrasarse.")
        if t.data_saver_enabled:
            warnings.append("El teléfono tiene activo el ahorro de datos: los avisos pueden retrasarse.")

        if critical:
            return "critical", critical + warnings
        if warnings:
            return "warning", warnings
        core = (t.nequi_installed, t.nequi_enabled, t.nequi_force_stopped)
        return ("unknown" if None in core else "optimal"), []

    def seconds_since_seen(self, now_utc: Optional[datetime] = None) -> int:
        ref = now_utc or datetime.utcnow()
        delta = (ref - self.last_seen_utc).total_seconds()
        return max(0, int(delta))

    def is_online(self, timeout_seconds: int = 90, now_utc: Optional[datetime] = None) -> bool:
        return self.seconds_since_seen(now_utc) <= timeout_seconds

    def is_actively_listening(self, timeout_seconds: int = 90, now_utc: Optional[datetime] = None) -> bool:
        return self.is_online(timeout_seconds, now_utc) and self.listener_enabled and self.listener_connected

    def status_code(self, timeout_seconds: int = 90, now_utc: Optional[datetime] = None) -> str:
        if not self.is_online(timeout_seconds, now_utc):
            return "offline"
        if self.listener_enabled and self.listener_connected:
            return "listening"
        return "linked_not_listening"

    def status_label(self, timeout_seconds: int = 90, now_utc: Optional[datetime] = None) -> str:
        code = self.status_code(timeout_seconds, now_utc)
        sms_active = self.sms_capture_enabled and self.sms_permission_granted
        if code == "listening":
            return "Enlazada · Escuchando Push + SMS" if sms_active else "Enlazada y escuchando Nequi"
        if code == "linked_not_listening":
            return "Enlazada · Solo respaldo SMS activo" if sms_active else "Enlazada (permiso/escucha Nequi inactiva)"
        return "Sin señal reciente"


class DevicePresenceRegistry:
    """Registro en memoria (thread-safe) del estado en vivo de teléfonos Android enlazados."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._devices: Dict[str, LinkedAndroidDevice] = {}

    def record_heartbeat(
        self,
        *,
        device_id: str,
        device_model: str,
        account_alias: str,
        ip_address: str,
        app_version: str,
        listener_enabled: bool,
        listener_connected: bool,
        battery_unrestricted: bool,
        pending_queue_count: int,
        last_event_text: str = "",
        sms_capture_enabled: bool = False,
        sms_permission_granted: bool = False,
        telemetry: NequiTelemetry = NequiTelemetry(),
    ) -> LinkedAndroidDevice:
        key = (device_id or f"{account_alias}_{ip_address}").strip() or "android_default"
        now = datetime.utcnow()
        with self._lock:
            existing = self._devices.get(key)
            event_note = last_event_text.strip() if last_event_text else (existing.last_event_text if existing else "")
            entry = LinkedAndroidDevice(
                device_id=key,
                device_model=device_model.strip() or "Dispositivo Android",
                account_alias=account_alias.strip() or "Caja Principal",
                ip_address=ip_address,
                app_version=app_version.strip() or "N/A",
                listener_enabled=bool(listener_enabled),
                listener_connected=bool(listener_connected),
                battery_unrestricted=bool(battery_unrestricted),
                pending_queue_count=max(0, int(pending_queue_count)),
                last_seen_utc=now,
                last_event_text=event_note,
                sms_capture_enabled=bool(sms_capture_enabled),
                sms_permission_granted=bool(sms_permission_granted),
                telemetry=telemetry,
                push_missing_since=existing.push_missing_since if existing else None,
            )
            self._devices[key] = entry
            return entry

    def record_deposit_activity(
        self,
        *,
        account_alias: str,
        ip_address: str,
        summary_text: str,
    ) -> None:
        """Anota actividad del teléfono ya enlazado. Solo su latido dice si está escuchando."""
        with self._lock:
            by_ip = [d for d in self._devices.values() if d.ip_address == ip_address]
            alias = account_alias.strip().lower()
            same_alias = [d for d in by_ip if d.account_alias.lower() == alias]
            for dev in (same_alias or by_ip)[:1]:
                dev.last_seen_utc = datetime.utcnow()
                dev.last_event_text = summary_text

    def record_push(self, account_alias: str) -> None:
        """Nequi notificó: funciona en los teléfonos de esa cuenta."""
        alias = account_alias.strip().lower()
        with self._lock:
            for dev in self._devices.values():
                if dev.account_alias.lower() == alias:
                    dev.push_missing_since = None

    def expect_push(self, account_alias: str, paid_at_utc: datetime) -> None:
        """Llegó un pago por SMS o correo sin su push: se espera de los teléfonos que escuchan esa cuenta."""
        now = datetime.utcnow()
        if abs((now - paid_at_utc).total_seconds()) > _RECENT_PAYMENT_SECONDS:
            return
        alias = account_alias.strip().lower()
        with self._lock:
            for dev in self._devices.values():
                if (
                    dev.account_alias.lower() == alias
                    and dev.push_missing_since is None
                    and dev.is_actively_listening(now_utc=now)
                ):
                    dev.push_missing_since = now

    def list_devices(self) -> List[LinkedAndroidDevice]:
        with self._lock:
            items = list(self._devices.values())
        return sorted(items, key=lambda d: d.last_seen_utc, reverse=True)

    def summarize_overall(self, timeout_seconds: int = 90) -> Dict[str, object]:
        devices = self.list_devices()
        now = datetime.utcnow()
        listening_count = sum(1 for d in devices if d.is_actively_listening(timeout_seconds, now))
        online_count = sum(1 for d in devices if d.is_online(timeout_seconds, now))
        if listening_count > 0:
            state = "listening"
            text = f"App Android enlazada y escuchando ({listening_count} activa{'s' if listening_count > 1 else ''})"
        elif online_count > 0:
            state = "warning"
            text = "App Android enlazada, pero lectura de notificaciones Nequi inactiva"
        elif devices:
            state = "offline"
            text = "App Android sin señal reciente (revisar Wi-Fi o batería)"
        else:
            state = "unlinked"
            text = "Ninguna App Android enlazada aún (escanea el QR desde el teléfono)"
        health = [(d.account_alias, *d.nequi_health(timeout_seconds, now)) for d in devices if d.is_online(timeout_seconds, now)]
        severity = ("optimal", "unknown", "warning", "critical")
        return {
            "nequi_health_state": max((h[1] for h in health), key=severity.index, default="unknown"),
            "health_warnings": [
                f"{alias}: {text}" if len(health) > 1 else text for alias, _, texts in health for text in texts
            ],
            "state": state,
            "text": text,
            "online_count": online_count,
            "listening_count": listening_count,
            "total_known": len(devices),
            "devices": devices,
        }


device_registry = DevicePresenceRegistry()
