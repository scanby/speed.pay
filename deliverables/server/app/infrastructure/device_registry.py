from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional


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
        now = datetime.utcnow()
        with self._lock:
            matched_key: Optional[str] = None
            for k, dev in self._devices.items():
                if dev.account_alias.lower() == account_alias.strip().lower() or dev.ip_address == ip_address:
                    matched_key = k
                    break
            if matched_key is not None:
                dev = self._devices[matched_key]
                dev.last_seen_utc = now
                dev.ip_address = ip_address
                dev.listener_enabled = True
                dev.listener_connected = True
                dev.last_event_text = summary_text
            else:
                key = f"auto_{account_alias.strip()}_{ip_address}"
                self._devices[key] = LinkedAndroidDevice(
                    device_id=key,
                    device_model="Agente Android",
                    account_alias=account_alias.strip() or "Caja Principal",
                    ip_address=ip_address,
                    app_version="Legacy",
                    listener_enabled=True,
                    listener_connected=True,
                    battery_unrestricted=True,
                    pending_queue_count=0,
                    last_seen_utc=now,
                    last_event_text=summary_text,
                )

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
        return {
            "state": state,
            "text": text,
            "online_count": online_count,
            "listening_count": listening_count,
            "total_known": len(devices),
            "devices": devices,
        }


device_registry = DevicePresenceRegistry()
