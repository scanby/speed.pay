from __future__ import annotations

import email
import imaplib
import re
import select
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional, Tuple

from app.domain.email_auth import is_authenticated_sender, parse_domains, resolve_authserv_id
from app.domain.entities import ServerSettings
from app.domain.services import parse_nequi_email
from app.infrastructure.config import logger, settings


class _PlainTextHtmlExtractor(HTMLParser):
    """Extrae únicamente texto visible de correos HTML sin ejecutar ni conservar scripts."""

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in ("script", "style", "head"):
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in ("script", "style", "head") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            cleaned = data.strip()
            if cleaned:
                self._chunks.append(cleaned)

    def get_text(self) -> str:
        return " ".join(self._chunks)


def _decode_mime_header(value: Optional[str]) -> str:
    if not value:
        return ""
    parts: List[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            enc = charset or "utf-8"
            try:
                parts.append(chunk.decode(enc, errors="replace"))
            except LookupError:
                parts.append(chunk.decode("utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_email_body(msg: Message) -> str:
    plain_parts: List[str] = []
    html_parts: List[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            disposition = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disposition:
                continue
            ctype = part.get_content_type().lower()
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if ctype == "text/plain":
                plain_parts.append(text)
            elif ctype == "text/html":
                html_parts.append(text)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            charset = msg.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
            if msg.get_content_type().lower() == "text/html":
                html_parts.append(text)
            else:
                plain_parts.append(text)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        extractor = _PlainTextHtmlExtractor()
        extractor.feed("\n".join(html_parts))
        return extractor.get_text().strip()
    return ""


def _parse_email_date(msg: Message) -> datetime:
    raw_date = msg.get("Date")
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
    return datetime.now(timezone.utc)


@dataclass
class EmailRuntimeSnapshot:
    state: str = "disabled"  # disabled | active | syncing | error
    message: str = "Canal correo IMAP desactivado (opcional)"
    last_checked_at: Optional[datetime] = None
    captured_count: int = 0
    dedup_count: int = 0


class EmailRuntimeTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snap = EmailRuntimeSnapshot()
        self._problem = ""

    def report_problem(self, message: str) -> None:
        """Problema que no detiene el canal, pero que se debe ver en el estado."""
        with self._lock:
            self._problem = message

    def take_problem(self) -> str:
        with self._lock:
            problem, self._problem = self._problem, ""
            return problem

    def set_status(self, state: str, message: str) -> None:
        with self._lock:
            self._snap.state = state
            self._snap.message = message
            self._snap.last_checked_at = datetime.now(timezone.utc)

    def increment_captured(self) -> None:
        with self._lock:
            self._snap.captured_count += 1

    def increment_dedup(self) -> None:
        with self._lock:
            self._snap.dedup_count += 1

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "state": self._snap.state,
                "message": self._snap.message,
                "last_checked_at": self._snap.last_checked_at.isoformat() if self._snap.last_checked_at else None,
                "captured_count": self._snap.captured_count,
                "dedup_count": self._snap.dedup_count,
            }


email_runtime_tracker = EmailRuntimeTracker()


# Cursor de un buzón enlazado cuando aún estaba vacío. 0 significa "sin enlazar todavía".
EMPTY_MAILBOX_CURSOR = -1

_UNVERIFIABLE_PROVIDER = (
    "no se puede comprobar la autenticidad de los correos de este proveedor. "
    "Usa Gmail o define EMAIL_AUTHSERV_ID en el archivo .env."
)


@dataclass(frozen=True)
class MailboxRead:
    items: List[dict]
    last_uid: int
    uidvalidity: str


def _read_uidvalidity(imap) -> str:
    """Identidad de la numeración del buzón, o vacío si el servidor no la informa."""
    try:
        value = imap.response("UIDVALIDITY")[1][0]
        return value.decode("ascii") if value.isdigit() else ""
    except (AttributeError, IndexError, TypeError):
        return ""


def _wait_for_idle_event(sock, max_seconds: float, keep_waiting: Callable[[], bool]) -> bool:
    deadline = time.monotonic() + max_seconds
    received = b""
    while time.monotonic() < deadline and keep_waiting():
        # TLS puede tener datos ya descifrados que select() no ve
        if not sock.pending() and not select.select([sock], [], [], 2.0)[0]:
            continue
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("El servidor de correo cerró la conexión.")
        received += chunk
        if re.search(rb"^\* \d+ EXISTS\r?$", received, re.MULTILINE):
            return True
        if re.search(rb"^NQP1 (NO|BAD)", received, re.MULTILINE):
            return False
        received = received[received.rfind(b"\n") + 1:]
    return True


class EmailImapService:
    """Lector IMAP TLS de respaldo para detectar correos de confirmación de Nequi."""

    @staticmethod
    def _open_ssl_connection(host: str, port: int, username: str, password: str, folder: str):
        context = ssl.create_default_context()
        imap = imaplib.IMAP4_SSL(host=host.strip(), port=int(port), ssl_context=context, timeout=15)
        imap.login(username.strip(), password)
        status, _ = imap.select(folder.strip() or "INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError(f"No se pudo abrir la carpeta IMAP '{folder}'.")
        return imap

    @classmethod
    def test_connection(
        cls,
        host: str,
        port: int,
        username: str,
        password: str,
        folder: str = "INBOX",
    ) -> Tuple[bool, str]:
        if not host.strip() or not username.strip() or not password:
            return False, "Completa servidor IMAP, correo y contraseña de aplicación."
        imap = None
        try:
            imap = cls._open_ssl_connection(host, port, username, password, folder)
            status, data = imap.uid("SEARCH", None, "ALL")
            total = 0
            if status == "OK" and data and data[0]:
                total = len(data[0].split())
            if resolve_authserv_id(host, settings.EMAIL_AUTHSERV_ID) is None:
                return False, f"La conexión funciona, pero {_UNVERIFIABLE_PROVIDER}"
            return True, f"Conexión IMAP exitosa ({folder}: {total} mensajes en bandeja)."
        except imaplib.IMAP4.error as exc:
            return False, f"Autenticación o acceso IMAP rechazado: {exc}"
        except Exception as exc:
            return False, f"Error conectando a {host}:{port}: {exc}"
        finally:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    pass

    @classmethod
    def fetch_new_deposits(cls, cfg: ServerSettings) -> Tuple[List[dict], int]:
        """Retorna (lista_de_depositos_parseados, nuevo_last_uid)."""
        read = cls.read_mailbox(cfg)
        return read.items, read.last_uid

    @classmethod
    def read_mailbox(cls, cfg: ServerSettings) -> MailboxRead:
        """
        En el primer enlace (email_last_uid == 0), posiciona el cursor en el último UID
        existente para evitar procesar correos históricos antiguos.
        El cursor solo cubre correos leídos: se detiene antes del primero que no se pudo descargar.
        """
        if not cfg.email_enabled:
            return MailboxRead([], cfg.email_last_uid, cfg.email_uidvalidity)
        if not cfg.email_imap_host.strip() or not cfg.email_username.strip() or not cfg.email_password:
            raise ValueError("Faltan credenciales IMAP (servidor, usuario o contraseña de aplicación).")

        authserv_id = resolve_authserv_id(cfg.email_imap_host, settings.EMAIL_AUTHSERV_ID)
        if authserv_id is None:
            raise ValueError(f"Canal correo detenido: {_UNVERIFIABLE_PROVIDER}")
        allowed_domains = parse_domains(settings.NEQUI_EMAIL_DOMAINS)

        imap = None
        parsed_items: List[dict] = []
        highest_uid = int(cfg.email_last_uid or 0)
        try:
            imap = cls._open_ssl_connection(
                cfg.email_imap_host,
                cfg.email_imap_port,
                cfg.email_username,
                cfg.email_password,
                cfg.email_folder,
            )

            uidvalidity = _read_uidvalidity(imap) or cfg.email_uidvalidity
            if cfg.email_uidvalidity and uidvalidity != cfg.email_uidvalidity:
                # El servidor renumeró los correos: el cursor viejo ya no significa nada
                highest_uid = 0
                logger.warning("El buzón %s fue renumerado por el proveedor; se reinicia el cursor.", cfg.email_username)
                email_runtime_tracker.report_problem(
                    "El proveedor renumeró el buzón: comprueba a mano los pagos recientes por correo."
                )

            if highest_uid == 0:
                status, data = imap.uid("SEARCH", None, "ALL")
                if status != "OK":
                    raise RuntimeError("El servidor de correo no devolvió la lista de mensajes.")
                uids = [int(x) for x in (data[0] or b"").split() if x.isdigit()] if data else []
                highest_uid = max(uids, default=EMPTY_MAILBOX_CURSOR)
                logger.info("Monitor IMAP inicializado en %s (cursor UID=%s).", cfg.email_username, highest_uid)
                return MailboxRead([], highest_uid, uidvalidity)

            search_range = f"{max(0, highest_uid) + 1}:*"
            status, data = imap.uid("SEARCH", None, "UID", search_range)
            if status != "OK":
                raise RuntimeError("El servidor de correo rechazó la búsqueda de mensajes nuevos.")
            if not data or not data[0]:
                return MailboxRead([], highest_uid, uidvalidity)

            candidate_uids = sorted(
                uid for uid in (int(x) for x in data[0].split() if x.isdigit()) if uid > highest_uid
            )
            if not candidate_uids:
                return MailboxRead([], highest_uid, uidvalidity)

            for uid in candidate_uids[:25]:
                f_status, msg_data = imap.uid("FETCH", str(uid), "(RFC822)")
                if f_status != "OK":
                    email_runtime_tracker.report_problem(f"No se pudo descargar el correo UID {uid}; se reintentará.")
                    logger.warning("Descarga IMAP fallida (UID=%s, %s); se reintentará.", uid, f_status)
                    break
                # Descarga correcta pero sin contenido: el correo se borró entre la búsqueda y la lectura
                highest_uid = uid
                raw_bytes = None
                for entry in msg_data or []:
                    if isinstance(entry, tuple) and len(entry) >= 2 and isinstance(entry[1], (bytes, bytearray)):
                        raw_bytes = bytes(entry[1])
                        break
                if not raw_bytes:
                    continue
                msg = email.message_from_bytes(raw_bytes)
                try:
                    subject = _decode_mime_header(msg.get("Subject"))
                    sender = _decode_mime_header(msg.get("From"))
                    body = _extract_email_body(msg)
                    parsed = parse_nequi_email(subject, sender, body, _parse_email_date(msg))
                except Exception:
                    # Un correo ilegible no puede frenar para siempre a los siguientes
                    logger.exception("Correo ilegible omitido (UID=%s).", uid)
                    email_runtime_tracker.report_problem(f"Se omitió un correo ilegible (UID {uid}); revísalo a mano.")
                    continue
                if parsed is not None and not is_authenticated_sender(msg, allowed_domains, authserv_id):
                    logger.warning(
                        "Correo con aspecto de pago descartado: remitente no verificado (UID=%s, De=%s).",
                        uid,
                        sender[:120],
                    )
                    continue
                if parsed is not None:
                    parsed["uid"] = uid
                    parsed_items.append(parsed)

            return MailboxRead(parsed_items, highest_uid, uidvalidity)
        finally:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:
                    pass

    @classmethod
    def wait_for_mail(
        cls, cfg: ServerSettings, max_seconds: float, keep_waiting: Callable[[], bool]
    ) -> bool:
        """
        Espera con IMAP IDLE (RFC 2177) a que cambie el buzón. Retorna False si el servidor no
        lo admite, para que se siga consultando cada cierto tiempo.
        """
        imap = cls._open_ssl_connection(
            cfg.email_imap_host, cfg.email_imap_port, cfg.email_username, cfg.email_password, cfg.email_folder
        )
        try:
            if "IDLE" not in imap.capabilities:
                return False
            # Un correo pudo llegar entre la última lectura y esta conexión
            first = max(0, cfg.email_last_uid) + 1
            status, data = imap.uid("SEARCH", None, "UID", f"{first}:*")
            if status == "OK" and data and any(int(u) >= first for u in (data[0] or b"").split()):
                return True
            imap.send(b"NQP1 IDLE\r\n")
            return _wait_for_idle_event(imap.sock, max_seconds, keep_waiting)
        finally:
            # Cerrar la conexión también termina IDLE
            try:
                imap.shutdown()
            except Exception:
                pass
