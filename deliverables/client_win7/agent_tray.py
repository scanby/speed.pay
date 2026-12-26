# -*- coding: utf-8 -*-
"""
Agente Nativo POS para Windows 7 / 10 / 11 (Python 3.8 compatible).
- Incluye Panel de Configuración local (Tkinter) para definir la IP estática del PC Servidor,
  puerto, nombre de caja, volumen y actualizaciones desatendidas sin recompilar.
- Mantiene conexión Socket.IO persistente en segundo plano con reconexión exponencial.
- Reproduce el audio MP3/WAV generado por el servidor usando winmm.dll nativo de Windows
  (sin dependencias C externas como pygame/SDL2 y evitando bloqueo de autoplay del navegador).
- Muestra icono en bandeja del sistema (Verde: Conectado / Rojo: Desconectado).
"""
import argparse
import collections
import queue
import re
import urllib.parse
import ctypes
import logging
import os
import subprocess
import tempfile
import threading
import time
import webbrowser
from logging.handlers import RotatingFileHandler

import pystray
import requests
import socketio
from PIL import Image, ImageDraw

from client_config import (
    build_server_url,
    config_exists,
    load_client_config,
    save_client_config,
)
from client_updater import (
    apply_unattended_client_update,
    check_client_update,
    get_client_version,
)
from config_window import open_config_dialog

LOG_DIR = os.path.join(os.path.expanduser("~"), ".nequipos_client", "logs")
os.makedirs(LOG_DIR, exist_ok=True)

logger = logging.getLogger("nequipos_win7_agent")
logger.setLevel(logging.INFO)
handler = RotatingFileHandler(
    os.path.join(LOG_DIR, "client_agent.log"),
    maxBytes=2 * 1024 * 1024,
    backupCount=5,
    encoding="utf-8",
)
handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
logger.addHandler(handler)


def create_status_icon(color_hex):
    image = Image.new("RGB", (64, 64), (15, 23, 42))
    draw = ImageDraw.Draw(image)
    draw.ellipse((10, 10, 54, 54), fill=color_hex)
    return image


def play_windows_audio_blocking(file_path, volume_percent=100):
    """Reproduce archivos MP3 o WAV nativamente en Windows 7/10/11 usando winmm.dll (MCI)."""
    if os.name != "nt":
        return
    winmm = ctypes.windll.winmm
    alias = "nequipos_tts_{0}".format(int(time.time() * 1000))
    mci_send = winmm.mciSendStringW
    mci_send('open "{0}" type mpegvideo alias {1}'.format(file_path, alias), None, 0, 0)
    try:
        # Volumen MCI en rango 0..1000
        mci_vol = max(0, min(1000, int(volume_percent) * 10))
        mci_send("setaudio {0} volume to {1}".format(alias, mci_vol), None, 0, 0)
        mci_send("play {0} wait".format(alias), None, 0, 0)
    finally:
        mci_send("close {0}".format(alias), None, 0, 0)


class PosTrayAgent(object):
    def __init__(self, initial_config):
        self.config = initial_config
        self.server_url = build_server_url(initial_config)
        self.running = True
        self.connected = False
        self.unauthorized = False
        self.reconnect_requested = False
        self.audio_queue = queue.Queue(maxsize=32)
        self.http_session = requests.Session()
        self.audio_cache_dir = os.path.join(os.path.expanduser("~"), ".nequipos_client", "audio_cache")
        os.makedirs(self.audio_cache_dir, exist_ok=True)
        self.announced_tx_ids = collections.OrderedDict()
        self.disconnect_started_at = None
        self.disconnect_notified = False
        self.tray_icon = None
        self.audio_worker = threading.Thread(target=self._audio_worker_loop, daemon=True)
        self.audio_worker.start()

        self.sio = socketio.Client(
            reconnection=True,
            reconnection_attempts=0,
            reconnection_delay=1,
            reconnection_delay_max=30,
            logger=False,
        )
        self._register_socket_events()

    def _register_socket_events(self):
        @self.sio.event
        def connect():
            self.connected = True
            self.unauthorized = False
            self.disconnect_started_at = None
            self.disconnect_notified = False
            logger.info("Conectado al servidor POS: %s", self.server_url)
            self._update_tray_visual()

        @self.sio.event
        def disconnect():
            self.connected = False
            if self.disconnect_started_at is None:
                self.disconnect_started_at = time.time()
            logger.warning("Desconectado del servidor POS. Reconexión automática activa.")
            self._update_tray_visual()

        @self.sio.event
        def connect_error(data):
            message = data.get("message") if isinstance(data, dict) else data
            self.unauthorized = message == "unauthorized"
            if self.unauthorized:
                logger.error("El servidor rechazó esta caja: falta el código de caja o cambió.")
            self._update_tray_visual()

        @self.sio.on("new_deposit")
        def on_new_deposit(payload):
            self._handle_deposit_event(payload, is_ready=False)

        @self.sio.on("deposit_audio_ready")
        def on_deposit_audio_ready(payload):
            self._handle_deposit_event(payload, is_ready=True)

    def _remember_tx_id(self, tx_id):
        if tx_id is None:
            return
        key = str(tx_id)
        self.announced_tx_ids[key] = True
        self.announced_tx_ids.move_to_end(key)
        while len(self.announced_tx_ids) > 512:
            self.announced_tx_ids.popitem(last=False)

    def _handle_deposit_event(self, payload, is_ready):
        if not isinstance(payload, dict):
            return
        if not self.config.get("audio_enabled", True) or not payload.get("tts_enabled", True):
            return
        audio_rel = payload.get("audio_url")
        if not audio_rel:
            return
        # El servidor envía "id" (0 = aviso de prueba, nunca deduplicar). Se acepta "tx_id" por compatibilidad.
        tx_id = payload.get("id")
        if tx_id is None:
            tx_id = payload.get("tx_id")
        dedup_key = None if tx_id in (None, 0, "0", "") else str(tx_id)
        if dedup_key is not None and dedup_key in self.announced_tx_ids:
            return
        logger.info("Audio de depósito encolado: id=%s", tx_id)
        try:
            full_url = urllib.parse.urljoin(self.server_url + "/", audio_rel)
            self.audio_queue.put_nowait((full_url, tx_id))
            if dedup_key is not None:
                self._remember_tx_id(dedup_key)
        except queue.Full:
            logger.warning("Cola de audio llena; se descartó id=%s", tx_id)

    def _audio_worker_loop(self):
        while True:
            item = self.audio_queue.get()
            try:
                self._download_and_play(item[0])
            except Exception as exc:
                logger.error("Error en worker de audio: %s", exc)
            finally:
                self.audio_queue.task_done()

    def _audio_cache_path(self, full_audio_url):
        path = urllib.parse.urlparse(full_audio_url).path
        filename = os.path.basename(path)
        if not filename or not re.match(r"^[A-Za-z0-9_.-]+\.(?:mp3|wav)$", filename, re.I):
            raise ValueError("Nombre de audio inválido")
        return os.path.join(self.audio_cache_dir, filename)

    def _trim_audio_cache(self):
        entries = []
        total_size = 0
        for name in os.listdir(self.audio_cache_dir):
            path = os.path.join(self.audio_cache_dir, name)
            if os.path.isfile(path) and not name.endswith(".tmp"):
                try:
                    stat = os.stat(path)
                    entries.append((stat.st_atime, path, stat.st_size))
                    total_size += stat.st_size
                except OSError:
                    pass
        entries.sort()
        while entries and (len(entries) > 200 or total_size > 30 * 1024 * 1024):
            _atime, path, size = entries.pop(0)
            try:
                os.remove(path)
                total_size -= size
            except OSError:
                pass

    def _get_cached_audio(self, full_audio_url):
        cache_path = self._audio_cache_path(full_audio_url)
        if os.path.isfile(cache_path):
            try:
                os.utime(cache_path, None)
            except OSError:
                pass
            return cache_path
        response = self.http_session.get(full_audio_url, timeout=6)
        response.raise_for_status()
        fd, temp_path = tempfile.mkstemp(prefix="audio_", suffix=".tmp", dir=self.audio_cache_dir)
        try:
            with os.fdopen(fd, "wb") as cache_file:
                cache_file.write(response.content)
            os.replace(temp_path, cache_path)
        finally:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        self._trim_audio_cache()
        return cache_path

    def _download_and_play(self, full_audio_url):
        try:
            audio_path = self._get_cached_audio(full_audio_url)
            vol = int(self.config.get("audio_volume", 100))
            play_windows_audio_blocking(audio_path, volume_percent=vol)
        except Exception as exc:
            logger.error("Error reproduciendo audio TTS %s: %s", full_audio_url, exc)

    def _update_tray_visual(self):
        if self.tray_icon is not None:
            if self.connected:
                color = "#16A34A"
                status_text = "En línea"
            elif self.unauthorized or not self.config.get("pos_code"):
                color = "#D97706"
                status_text = "Código de caja requerido o rechazado"
            else:
                color = "#DC2626"
                status_text = "Desconectado"
            if (not self.connected and self.disconnect_started_at is not None and
                    time.time() - self.disconnect_started_at >= 30 and not self.disconnect_notified):
                self.disconnect_notified = True
                try:
                    self.tray_icon.notify("No hay conexión con el servidor desde hace más de 30 segundos.", "NequiPay POS")
                except Exception:
                    pass
            label = self.config.get("pos_label", "Caja POS")
            self.tray_icon.icon = create_status_icon(color)
            self.tray_icon.title = "NequiPay POS · {0} ({1})".format(label, status_text)

    def open_pos_kiosk(self, _icon=None, _item=None):
        target = self.server_url + "/pos/"
        if self.config.get("audio_enabled", True):
            target += "?audio=agente"
        if self.config.get("auto_login_kiosk", False):
            code = str(self.config.get("pos_code", "")).strip()
            if code:
                # Fragmento #: nunca viaja en la petición HTTP ni queda en logs del servidor
                target += "#autologin=" + urllib.parse.quote(code, safe="")
        if not self.config.get("kiosk_mode", True):
            webbrowser.open(target)
            return

        chrome_paths = [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
        for exe in chrome_paths:
            if os.path.exists(exe):
                subprocess.Popen([exe, "--app=" + target, "--window-size=1280,800"])
                return
        webbrowser.open(target)

    def open_configuration_panel(self, _icon=None, _item=None):
        def _run_ui():
            def on_saved(new_cfg):
                code_changed = new_cfg.get("pos_code") != self.config.get("pos_code")
                self.config = new_cfg
                new_url = build_server_url(new_cfg)
                if new_url != self.server_url or code_changed:
                    self.server_url = new_url
                    self.reconnect_requested = True
                    try:
                        if self.sio.connected:
                            self.sio.disconnect()
                    except Exception:
                        pass
                self._update_tray_visual()
                logger.info("Configuración actualizada en vivo -> %s", self.server_url)

            open_config_dialog(on_save_callback=on_saved)

        threading.Thread(target=_run_ui, daemon=True).start()

    def _socket_loop(self):
        backoff = 1
        while self.running:
            if self.reconnect_requested:
                self.reconnect_requested = False
                backoff = 1

            if not self.sio.connected:
                try:
                    self.sio.connect(
                        self.server_url,
                        auth={
                            "agent": "win7_python_tray",
                            "pos_label": self.config.get("pos_label", "Caja"),
                            "pos_code": self.config.get("pos_code", ""),
                        },
                        transports=["websocket", "polling"],
                    )
                    backoff = 1
                except Exception as exc:
                    if self.disconnect_started_at is None:
                        self.disconnect_started_at = time.time()
                    logger.warning(
                        "Fallo conexión Socket.IO a %s (%s). Reintento en %ds",
                        self.server_url,
                        exc,
                        backoff,
                    )
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                    continue
            else:
                try:
                    self.sio.emit("heartbeat_ping", {"ts": time.time()})
                except Exception:
                    pass
            self._update_tray_visual()
            time.sleep(5)

    def _auto_update_loop(self):
        time.sleep(45)
        while self.running:
            try:
                if self.config.get("auto_update_enabled", True):
                    res = check_client_update(self.config.get("github_repo", ""))
                    if res["status"] == "update_available" and res.get("download_url"):
                        logger.info(
                            "Actualización desatendida detectada: v%s -> v%s",
                            res["current_version"],
                            res["latest_version"],
                        )
                        ok, msg = apply_unattended_client_update(
                            res["download_url"],
                            res.get("sha256_sums_url"),
                        )
                        logger.info("Resultado actualización desatendida: %s (%s)", ok, msg)
                        if ok:
                            os._exit(0)
            except Exception as exc:
                logger.warning("Fallo verificando actualización automática: %s", exc)
            time.sleep(6 * 3600)

    def stop(self, _icon=None, _item=None):
        self.running = False
        try:
            self.sio.disconnect()
        except Exception:
            pass
        if self.tray_icon is not None:
            self.tray_icon.stop()

    def run(self):
        worker = threading.Thread(target=self._socket_loop, daemon=True)
        worker.start()
        updater_worker = threading.Thread(target=self._auto_update_loop, daemon=True)
        updater_worker.start()

        ver_label = "Configurar Servidor y Actualizaciones (v{0})".format(get_client_version())
        menu = pystray.Menu(
            pystray.MenuItem("Abrir Monitor POS", self.open_pos_kiosk, default=True),
            pystray.MenuItem(ver_label, self.open_configuration_panel),
            pystray.MenuItem("Salir", self.stop),
        )
        self.tray_icon = pystray.Icon(
            "nequipos_client",
            create_status_icon("#DC2626"),
            "NequiPay POS (Conectando...)",
            menu,
        )
        self._update_tray_visual()
        if self.config.get("auto_open_browser", True):
            self.open_pos_kiosk()
        self.tray_icon.run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Agente POS NequiPay para Windows 7/10/11")
    parser.add_argument("--server-ip", default=None, help="IP estática del Servidor Central")
    parser.add_argument("--port", type=int, default=None, help="Puerto del Servidor Central")
    parser.add_argument("--configure", action="store_true", help="Abrir panel de configuración al iniciar")
    args = parser.parse_args()

    if args.configure or not config_exists():
        open_config_dialog()

    cfg = load_client_config()
    if args.server_ip or args.port:
        if args.server_ip:
            cfg["server_ip"] = args.server_ip
        if args.port:
            cfg["server_port"] = args.port
        cfg = save_client_config(cfg)

    agent = PosTrayAgent(initial_config=cfg)
    agent.run()
