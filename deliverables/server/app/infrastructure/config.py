from __future__ import annotations

import io
import logging
import os
import socket
import sys
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Deque, List

from pydantic_settings import BaseSettings, SettingsConfigDict


def ensure_stdio_streams() -> None:
    """
    En ejecutables PyInstaller compilados con --windowed (sin consola),
    sys.stdout y sys.stderr son None. Redirigirlos evita fallos en uvicorn/logging.
    """
    if sys.stdout is None:
        sys.stdout = io.StringIO()
    if sys.stderr is None:
        sys.stderr = io.StringIO()


ensure_stdio_streams()


def get_runtime_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent


RUNTIME_DIR = get_runtime_base_dir()
if getattr(sys, "frozen", False):
    os.chdir(str(RUNTIME_DIR))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(RUNTIME_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "NequiPay POS Server"
    SERVER_HOST: str = "0.0.0.0"
    SERVER_PORT: int = 8000
    DATABASE_URL: str = f"sqlite:///{(RUNTIME_DIR / 'data' / 'nequipos.db').as_posix()}"
    LOG_DIR: str = str(RUNTIME_DIR / "logs")
    AUDIO_DIR: str = str(RUNTIME_DIR / "static" / "audio")
    JWT_SECRET_KEY: str = "nequipos-dev-secret-change-in-production-64-bytes-minimum"
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = 720
    COOKIE_SECURE: bool = False
    IDEMPOTENCY_WINDOW_SECONDS: int = 120
    CROSS_CHANNEL_DEDUP_WINDOW_SECONDS: int = 180
    TTS_VOICE: str = "es-CO-SalomeNeural"
    TTS_TIMEOUT_SECONDS: float = 6.0


settings = Settings()


class GuiLogBufferHandler(logging.Handler):
    """Almacena las últimas líneas de log en memoria para mostrarlas en la interfaz gráfica."""

    def __init__(self, maxlen: int = 300) -> None:
        super().__init__()
        self._lines: Deque[str] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._lines.append(msg)
        except Exception:
            pass

    def get_lines(self) -> List[str]:
        return list(self._lines)


gui_log_buffer = GuiLogBufferHandler(maxlen=300)


def detect_lan_ip() -> str:
    """Detecta la IPv4 local activa en la interfaz LAN sin requerir conexión a internet real."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
    except OSError:
        try:
            ip = socket.gethostbyname(socket.gethostname())
        except OSError:
            ip = "127.0.0.1"
    finally:
        sock.close()
    return ip


def detect_all_lan_ips() -> List[str]:
    """Retorna todas las direcciones IPv4 locales no-loopback detectadas en los adaptadores."""
    ips: List[str] = []
    primary = detect_lan_ip()
    if primary and not primary.startswith("127."):
        ips.append(primary)
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    if not ips:
        ips.append("127.0.0.1")
    return ips


def configure_logging() -> logging.Logger:
    log_dir = Path(settings.LOG_DIR)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "nequipos_server.log"

    logger = logging.getLogger("nequipos")
    logger.setLevel(logging.INFO)

    if not logger.handlers:
        formatter = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        file_handler = RotatingFileHandler(
            filename=str(log_file),
            maxBytes=5 * 1024 * 1024,  # 5 MB por archivo
            backupCount=10,            # Hasta 50 MB históricos
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)

        gui_log_buffer.setFormatter(formatter)
        logger.addHandler(file_handler)
        logger.addHandler(gui_log_buffer)

        if sys.stderr is not None and not isinstance(sys.stderr, io.StringIO):
            console_handler = logging.StreamHandler(sys.stderr)
            console_handler.setFormatter(formatter)
            logger.addHandler(console_handler)

    return logger


logger = configure_logging()
