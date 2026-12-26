"""Dobles y base de datos aislada para probar el flujo de pagos sin red ni voz real."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.application.dtos import DepositIngestIn
from app.domain.entities import DepositSource
from app.domain.exceptions import DuplicateTransactionError
from app.presentation.dependencies import get_deposit_use_cases

T0 = datetime(2026, 12, 26, 15, 0, 10, tzinfo=timezone.utc)
PUSH, SMS = DepositSource.ANDROID_NOTIFICATION, DepositSource.ANDROID_SMS
MAIL, TEST = DepositSource.EMAIL_IMAP, DepositSource.MANUAL_TEST


class Screens:
    """Cajas conectadas: guarda lo que se les envía, en orden."""

    def __init__(self, broken=False):
        self.events, self.broken = [], broken

    async def broadcast_deposit(self, payload):
        if self.broken:
            raise OSError("sin conexión")
        self.events.append(("new_deposit", payload))

    async def broadcast_audio_ready(self, payload):
        self.events.append(("deposit_audio_ready", payload))


class Voice:
    """Voz con caché. result es el archivo generado o una excepción."""

    def __init__(self, result="nuevo.mp3", cached=None):
        self.result, self.cached, self.phrases = result, cached, []

    def get_cached_audio(self, phrase, voice=None):
        return self.cached

    async def synthesize_deposit_phrase(self, phrase, tx_hash="", voice=None, local_only=False):
        self.phrases.append(phrase)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def notice(source=PUSH, sender="Carlos Mendoza", raw="Pago recibido", seconds=0, amount="20000", alias="Caja"):
    return DepositIngestIn(
        account_alias=alias, sender_name=sender, amount_cop=Decimal(amount), raw_notification=raw,
        captured_at=T0 + timedelta(seconds=seconds), source=source,
    )


@contextmanager
def use_cases(sessions, voice=None, screens=None):
    with sessions() as db:
        uc = get_deposit_use_cases(db)
        uc._tts, uc._ws = voice or Voice(), screens or Screens()
        yield uc


async def ingest(sessions, item, voice=None, screens=None):
    """Devuelve el pago creado, o None si el aviso era de un pago ya guardado."""
    with use_cases(sessions, voice, screens) as uc:
        try:
            return await uc.ingest_deposit(item, "10.0.0.2")
        except DuplicateTransactionError:
            return None


def payments(sessions):
    with use_cases(sessions) as uc:
        return uc.get_history(T0.date(), T0.date())
