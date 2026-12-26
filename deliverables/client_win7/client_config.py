# -*- coding: utf-8 -*-
"""
Persistencia de configuración local para el Agente Cliente POS (Windows 7/10/11).
Almacena la IP estática del PC Servidor, puerto, modo kiosco y volumen en JSON local.
"""
import json
import os
import time
import requests

CONFIG_DIR = os.path.join(os.path.expanduser("~"), ".nequipos_client")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

DEFAULT_CONFIG = {
    "server_ip": "192.168.1.50",
    "server_port": 8000,
    "kiosk_mode": True,
    "auto_open_browser": True,
    "start_with_windows": False,
    "auto_login_kiosk": False,
    "audio_volume": 100,
    "audio_enabled": True,
    "pos_label": "Caja 1",
    # Lo muestra el servidor en Configuración. Sin él, el servidor no envía los avisos.
    "pos_code": "",
    # Vacío a propósito: un nombre de ejemplo lo podría registrar cualquiera y servir un .exe
    "github_repo": "",
    "auto_update_enabled": True,
}


def config_exists():
    return os.path.exists(CONFIG_PATH)


def load_client_config():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        merged = dict(DEFAULT_CONFIG)
        merged.update(data)
        return merged
    except Exception:
        return dict(DEFAULT_CONFIG)


def save_client_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    clean = {
        "server_ip": str(cfg.get("server_ip", "192.168.1.50")).strip(),
        "server_port": int(cfg.get("server_port", 8000)),
        "kiosk_mode": bool(cfg.get("kiosk_mode", True)),
        "auto_open_browser": bool(cfg.get("auto_open_browser", True)),
        "start_with_windows": bool(cfg.get("start_with_windows", False)),
        "auto_login_kiosk": bool(cfg.get("auto_login_kiosk", False)),
        "audio_volume": max(0, min(100, int(cfg.get("audio_volume", 100)))),
        "audio_enabled": bool(cfg.get("audio_enabled", True)),
        "pos_label": str(cfg.get("pos_label", "Caja 1")).strip() or "Caja 1",
        "pos_code": str(cfg.get("pos_code", "")).strip().upper(),
        "github_repo": str(cfg.get("github_repo", "")).strip(),
        "auto_update_enabled": bool(cfg.get("auto_update_enabled", True)),
    }
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2, ensure_ascii=False)
    return clean


def build_server_url(cfg):
    return "http://{0}:{1}".format(cfg["server_ip"], cfg["server_port"])


def test_server_connection(server_ip, server_port):
    url = "http://{0}:{1}/api/health".format(str(server_ip).strip(), int(server_port))
    started = time.time()
    try:
        resp = requests.get(url, timeout=3.5)
        latency_ms = int((time.time() - started) * 1000)
        if resp.status_code == 200:
            data = resp.json()
            return True, "Conexión exitosa ({0} ms) · IP Servidor: {1}".format(
                latency_ms, data.get("lan_ip", server_ip)
            )
        return False, "Servidor respondió HTTP {0}".format(resp.status_code)
    except Exception as exc:
        return False, "Sin respuesta del servidor ({0})".format(exc)


def verify_pos_connection(cfg, timeout=3.5):
    """Verifica conectividad y Código de caja mediante header, nunca query string."""
    url = build_server_url(cfg).rstrip("/") + "/api/pos/verify"
    code = str(cfg.get("pos_code", "")).strip()
    started = time.time()
    try:
        response = requests.get(url, headers={"X-Pos-Code": code}, timeout=timeout)
    except requests.RequestException as exc:
        return False, "Servidor inalcanzable o error de red: {0}".format(exc)
    elapsed_ms = int((time.time() - started) * 1000)
    if response.status_code == 401:
        return False, "El servidor responde, pero el código de caja no coincide."
    if response.status_code == 200:
        version = "?"
        try:
            data = response.json()
            version = data.get("app_version") or data.get("version") or data.get("server_version") or "?"
        except (ValueError, AttributeError):
            pass
        return True, "Conectado y código de caja verificado (v{0} · {1} ms).".format(version, elapsed_ms)
    return False, "El servidor responde, pero devolvió HTTP {0}.".format(response.status_code)
