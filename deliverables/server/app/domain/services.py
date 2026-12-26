from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parseaddr
from typing import Iterable, Optional

from app.domain.entities import PROVIDER_DAVIPLATA, PROVIDER_NEQUI, DepositSource, DepositTransaction


_UNIDADES = (
    "",
    "un",
    "dos",
    "tres",
    "cuatro",
    "cinco",
    "seis",
    "siete",
    "ocho",
    "nueve",
)

_ESPECIALES = {
    10: "diez",
    11: "once",
    12: "doce",
    13: "trece",
    14: "catorce",
    15: "quince",
    16: "dieciséis",
    17: "diecisiete",
    18: "dieciocho",
    19: "diecinueve",
    20: "veinte",
    21: "veintiún",
    22: "veintidós",
    23: "veintitrés",
    24: "veinticuatro",
    25: "veinticinco",
    26: "veintiséis",
    27: "veintisiete",
    28: "veintiocho",
    29: "veintinueve",
}

_DECENAS = (
    "",
    "",
    "",
    "treinta",
    "cuarenta",
    "cincuenta",
    "sesenta",
    "setenta",
    "ochenta",
    "noventa",
)

_CENTENAS = (
    "",
    "ciento",
    "doscientos",
    "trescientos",
    "cuatrocientos",
    "quinientos",
    "seiscientos",
    "setecientos",
    "ochocientos",
    "novecientos",
)


def _convertir_menor_mil(n: int) -> str:
    if n == 0:
        return ""
    if n == 100:
        return "cien"
    partes = []
    centenas = n // 100
    resto = n % 100
    if centenas > 0:
        partes.append(_CENTENAS[centenas])
    if resto > 0:
        if resto in _ESPECIALES:
            partes.append(_ESPECIALES[resto])
        elif resto < 10:
            partes.append(_UNIDADES[resto])
        else:
            dec = resto // 10
            uni = resto % 10
            if uni == 0:
                partes.append(_DECENAS[dec])
            else:
                partes.append(f"{_DECENAS[dec]} y {_UNIDADES[uni]}")
    return " ".join(partes)


def entero_a_letras(numero: int) -> str:
    if numero == 0:
        return "cero"
    if numero < 0:
        return f"menos {entero_a_letras(abs(numero))}"

    millones = numero // 1_000_000
    miles = (numero % 1_000_000) // 1_000
    unidades = numero % 1_000

    partes = []
    if millones > 0:
        if millones == 1:
            partes.append("un millón")
        else:
            partes.append(f"{entero_a_letras(millones)} millones")

    if miles > 0:
        if miles == 1:
            partes.append("mil")
        else:
            partes.append(f"{_convertir_menor_mil(miles)} mil")

    if unidades > 0:
        partes.append(_convertir_menor_mil(unidades))

    return " ".join(partes).strip()


def monto_a_letras(monto: Decimal) -> str:
    """Convierte un monto COP a frase legible en español para síntesis TTS."""
    entero = int(monto)
    centavos = int((monto - Decimal(entero)) * 100)
    sufijo_moneda = "peso" if entero == 1 else "pesos"
    texto_entero = entero_a_letras(entero)
    if entero >= 1_000_000 and entero % 1_000_000 == 0:
        sufijo_moneda = "de pesos"

    if centavos > 0:
        texto_centavos = entero_a_letras(centavos)
        sufijo_cent = "centavo" if centavos == 1 else "centavos"
        return f"{texto_entero} {sufijo_moneda} con {texto_centavos} {sufijo_cent}"

    return f"{texto_entero} {sufijo_moneda}"


def compute_idempotency_hash(
    account_id: int,
    source: DepositSource,
    sender_name: str,
    amount_cop: Decimal,
    captured_at: datetime,
    raw_notification: str,
    provider: str = PROVIDER_NEQUI,
) -> str:
    """
    Identifica un aviso concreto, no "un pago parecido". Un reintento de red repite
    exactamente el mismo instante de captura y el mismo texto; un segundo pago del
    mismo cliente por el mismo monto trae otro instante y debe registrarse.
    """
    fields = [
        str(account_id),
        source.value,
        normalize_person_name(sender_name),
        f"{amount_cop.quantize(Decimal('0.01'))}",
        _to_utc_naive(captured_at).isoformat(timespec="microseconds"),
        hashlib.sha256(raw_notification.encode("utf-8")).hexdigest(),
    ]
    # Nequi conserva la huella de siempre: los avisos ya guardados se siguen reconociendo
    if provider != PROVIDER_NEQUI:
        fields.append(provider)
    return hashlib.sha256("|".join(fields).encode("utf-8")).hexdigest()


_GENERIC_SENDERS = frozenset({
    "",
    "cliente",
    "cliente nequi",
    "cliente qr",
    "cliente qr sms",
    "cliente qr email",
    "cliente sms",
    "pago qr",
    "qr negocios",
    "nequi negocios",
    "nequi",
    "cliente daviplata",
    "cliente daviplata qr sms",
    "cliente daviplata qr email",
    "daviplata",
    "infodaviplata",
    "desconocido",
    "sin remitente",
    "sistema pos",
})

_REFERENCE_PATTERNS = (
    re.compile(r"\b(?:ref(?:erencia)?|comprobante|mov(?:imiento)?|aprob(?:acion)?|cod(?:igo)?)\s*[:.#-]?\s*([A-Z]{0,3}\d{5,16})\b", re.IGNORECASE),
    re.compile(r"\b(M\d{6,14})\b"),
)


def _strip_accents(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_person_name(name: str) -> str:
    cleaned = _strip_accents(name or "").lower()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return " ".join(cleaned.split())


def is_generic_sender(name: str) -> bool:
    norm = normalize_person_name(name)
    return norm in _GENERIC_SENDERS


def extract_reference_code(raw_text: str) -> Optional[str]:
    if not raw_text:
        return None
    plain = _strip_accents(raw_text)
    for pattern in _REFERENCE_PATTERNS:
        match = pattern.search(plain)
        if match:
            return match.group(1).upper()
    return None


def senders_match(sender_a: str, sender_b: str, allow_generic_wildcard: bool = False) -> bool:
    norm_a = normalize_person_name(sender_a)
    norm_b = normalize_person_name(sender_b)
    if norm_a == norm_b:
        return True
    if allow_generic_wildcard and (norm_a in _GENERIC_SENDERS or norm_b in _GENERIC_SENDERS):
        return True
    if norm_a in _GENERIC_SENDERS or norm_b in _GENERIC_SENDERS:
        return False
    tokens_a = {t for t in norm_a.split() if len(t) >= 2}
    tokens_b = {t for t in norm_b.split() if len(t) >= 2}
    if not tokens_a or not tokens_b:
        return False
    # Coincidencia si comparten todos los tokens del nombre más corto (ej. "Carlos Mendoza" vs "Carlos")
    if tokens_a.issubset(tokens_b) or tokens_b.issubset(tokens_a):
        return True
    return len(tokens_a & tokens_b) >= 2


def merge_confirmed_channels(existing_csv: str, base_source: DepositSource, new_source: DepositSource) -> str:
    channels = []
    for raw in [*(existing_csv or "").split(","), base_source.value, new_source.value]:
        cleaned = raw.strip()
        if cleaned and cleaned not in channels:
            channels.append(cleaned)
    return ",".join(channels)


def parse_confirmed_channels(existing_csv: str, base_source: DepositSource) -> list[str]:
    channels = []
    for raw in [*(existing_csv or "").split(","), base_source.value]:
        cleaned = raw.strip()
        if cleaned and cleaned not in channels:
            channels.append(cleaned)
    return channels


def _to_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def find_cross_channel_duplicate(
    candidates: Iterable[DepositTransaction],
    *,
    account_id: int,
    sender_name: str,
    amount_cop: Decimal,
    raw_notification: str,
    source: DepositSource,
    captured_at: datetime,
    window_seconds: int = 180,
    provider: str = PROVIDER_NEQUI,
) -> Optional[DepositTransaction]:
    """
    Detecta si un aviso entrante corresponde a un pago ya registrado.

    - Una prueba nunca es un pago, y dos billeteras distintas nunca son el mismo pago.
    - Con referencia en ambos avisos, la referencia decide.
    - Por el mismo canal solo es duplicado el mismo aviso (idéntico instante de captura):
      dos pagos iguales seguidos son dos pagos.
    - Por otro canal se empareja con el pago más cercano en el tiempo, prefiriendo
      coincidencia de nombre sobre un remitente genérico.
    """
    if source == DepositSource.MANUAL_TEST:
        return None
    target_amount = amount_cop.quantize(Decimal("0.01"))
    target_dt = _to_utc_naive(captured_at)
    incoming_ref = extract_reference_code(raw_notification)
    best: Optional[DepositTransaction] = None
    best_rank: tuple[bool, float] = (True, float("inf"))

    for tx in candidates:
        if tx.account_id != account_id or tx.provider != provider or tx.source == DepositSource.MANUAL_TEST:
            continue
        if tx.amount_cop.quantize(Decimal("0.01")) != target_amount:
            continue

        existing_ref = extract_reference_code(tx.raw_notification)
        # Si ambos mensajes traen número de comprobante/referencia, ese dato manda
        if incoming_ref and existing_ref:
            if incoming_ref == existing_ref:
                return tx
            continue

        delta_sec = abs((target_dt - _to_utc_naive(tx.captured_at)).total_seconds())
        existing_channels = parse_confirmed_channels(tx.confirmed_channels, tx.source)
        is_cross_channel = source.value not in existing_channels

        if is_cross_channel:
            if delta_sec <= window_seconds and senders_match(
                sender_name,
                tx.sender_name,
                allow_generic_wildcard=True,
            ):
                rank = (not senders_match(sender_name, tx.sender_name), delta_sec)
                if rank < best_rank:
                    best, best_rank = tx, rank
        elif (
            source == tx.source
            and delta_sec == 0
            and normalize_person_name(sender_name) == normalize_person_name(tx.sender_name)
        ):
            return tx

    return best


def build_tts_phrase(amount_cop: Decimal, provider: str = PROVIDER_NEQUI) -> str:
    if provider == PROVIDER_DAVIPLATA:
        return f"Aviso DaviPlata: {monto_a_letras(amount_cop)}."
    return f"Pago por el valor de {monto_a_letras(amount_cop)}"


def build_test_phrase(amount_cop: Decimal) -> str:
    return f"Esto es una prueba, no es un pago. {monto_a_letras(amount_cop)}"


_EMAIL_NEGATIVE_KEYWORDS = (
    "enviaste",
    "pagaste",
    "retiraste",
    "sacaste",
    "compraste",
    "recargaste",
    "debito",
    "rechazada",
    "rechazado",
    "codigo de verificacion",
    "clave dinamica",
    "no la compartas",
    "estado de cuenta",
    "extracto",
    "factura",
    "cuota",
    "vencimiento",
    "iniciaste sesion",
    "cambio de clave",
    "alerta de seguridad",
)

_EMAIL_SENDER_AFTER_DE = re.compile(
    r"(?:recibiste|te\s+enviaron|te\s+transfirieron|te\s+lleg[oó]|lleg[oó]|pago\s+recibido|transferencia\s+recibida|nuevo\s+ingreso)"
    r"(?:\s+(?:plata|dinero|un\s+env[ií]o|un\s+pago|una\s+transferencia|transferencia|pago|con\s+qr|por\s+qr|qr|en\s+tu\s+nequi|a\s+tu\s+nequi|por|de))*"
    r"\s*(?:\$|COP)?\s*(\d[\d.,]*)\s*(?:con\s+qr\s+|por\s+qr\s+)?(?:de|por\s+parte\s+de)\s+"
    r"([A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]{2,80}?)(?:\s+(?:en|a)\s+tu\s+(?:nequi|qr|cuenta|negocio|llave)|\s+el\s+\d|\s+ref|[.!,\n]|$)",
    re.IGNORECASE,
)

_EMAIL_SENDER_BEFORE_SENT = re.compile(
    r"([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]{1,60}?)\s+te\s+(?:envi[oó]|transfiri[oó])"
    r"(?:\s+(?:plata|dinero|un\s+pago|por|de))*\s*(?:\$|COP)?\s*(\d[\d.,]*)",
    re.IGNORECASE,
)

_EMAIL_AMOUNT_ONLY = re.compile(
    r"(?:recibiste|te\s+pagaron|te\s+enviaron|te\s+transfirieron|te\s+lleg[oó]|pago\s+recibido|pago\s+con\s+qr|pago\s+qr|nuevo\s+pago|transferencia\s+recibida|abono\s+(?:de|por)|valor\s*(?:del\s+pago|pagado|recibido)?)"
    r"(?:\s+(?:plata|dinero|un\s+env[ií]o|un\s+pago|una\s+transferencia|transferencia|pago|con\s+qr|por\s+qr|qr|exitoso|por\s+llave|en\s+tu\s+nequi|a\s+tu\s+nequi|por|de|:))*"
    r"\s*(?:\$|COP)?\s*(\d[\d.,]+)",
    re.IGNORECASE,
)


_DAVIPLATA_DOMAINS = ("daviplata.com", "davivienda.com")

_DAVIPLATA_NEGATIVE_KEYWORDS = (
    "pasaste",
    "transferiste",
    "realizaste",
    "has enviado",
    "ha enviado desde",
    "desde tu daviplata",
    "desde su daviplata",
    "sacar plata",
    "bit.ly",
    "haz clic",
    "ingresa aqui",
    "retenida",
    "retenido",
)

_LINK_HOST = re.compile(r"(?:https?://|\bwww\.)([^\s/?#\\<>\"')]*)", re.IGNORECASE)

# Exige "$" o "COP": sin ello, un número de comprobante pasaría por importe
_DAVIPLATA_INCOME = (
    r"(?:recibiste|ha(?:s)?\s+recibido|(?:le|te)\s+(?:han\s+abonado|abonaron|pasaron|enviaron|transfirieron|pagaron|lleg[oó])"
    r"|abono|pago\s+qr|transfiya\s+recibid[oa]|transferencia\s+recibida)"
    r"(?:\s+(?:plata|dinero|un|una|abono|pago|env[ií]o|transferencia|transfiya|qr|con|por|de|valor|(?:en|a)\s+(?:tu|su)\s+daviplata))*"
    r"\s*:?\s*(?:\$|COP)\s*(\d[\d.,]*)"
)

_DAVIPLATA_FROM_SENDER = re.compile(
    _DAVIPLATA_INCOME + r"\s+(?:de|por\s+parte\s+de)\s+([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]{1,79}?)"
    r"(?:\s+(?:en|a)\s+(?:tu|su)\s|\s+(?:por|con)\s|\s+el\s+\d|\s+ref|[.!,\n|]|$)",
    re.IGNORECASE,
)

_DAVIPLATA_SENDER_PASSED = re.compile(
    r"([A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ0-9\s.'-]{1,60}?)\s+(?:te|le)\s+(?:pas[oó]|envi[oó]|transfiri[oó])"
    r"(?:\s+(?:plata|dinero|un\s+pago|por|de))*\s*(?:\$|COP)\s*(\d[\d.,]*)",
    re.IGNORECASE,
)

_DAVIPLATA_AMOUNT = re.compile(_DAVIPLATA_INCOME, re.IGNORECASE)


def _is_daviplata_email(sender_norm: str, text_norm: str) -> bool:
    """Decide por la dirección del remitente; el texto solo cuenta si la dirección no es de ninguna de las dos."""
    domain = parseaddr(sender_norm)[1].rpartition("@")[2]
    if any(domain == d or domain.endswith("." + d) for d in _DAVIPLATA_DOMAINS):
        return "daviplata" in sender_norm or "daviplata" in text_norm
    if "nequi" in sender_norm:
        return False
    return "daviplata" in sender_norm or ("daviplata" in text_norm and "nequi" not in text_norm)


def _has_foreign_link(text: str) -> bool:
    """Enlace a un sitio ajeno a DaviPlata. Los del pie oficial del correo no son sospechosos."""
    for host in _LINK_HOST.findall(text):
        host = host.lower().rstrip(".,;:!")
        if not any(host == d or host.endswith("." + d) for d in _DAVIPLATA_DOMAINS):
            return True
    return False


def _parse_daviplata_text(subject: str, body: str) -> Optional[tuple[Decimal, str]]:
    combined = f"{subject} | {body}"
    combined_norm = _strip_accents(combined).lower()
    if any(bad in combined_norm for bad in (*_EMAIL_NEGATIVE_KEYWORDS, *_DAVIPLATA_NEGATIVE_KEYWORDS)):
        return None
    if _has_foreign_link(combined):
        return None
    texts = (subject, body)
    for text in texts:
        match = _DAVIPLATA_FROM_SENDER.search(text)
        amount = normalize_colombian_amount(match.group(1)) if match else None
        if amount:
            return amount, match.group(2).strip().rstrip(".,!;:")
        match = _DAVIPLATA_SENDER_PASSED.search(text)
        amount = normalize_colombian_amount(match.group(2)) if match else None
        if amount:
            name = re.sub(r"^(?:info\s*)?daviplata\s+", "", match.group(1).strip(), flags=re.IGNORECASE)
            if not name.lower().startswith(("alguien", "daviplata", "infodaviplata")):
                return amount, name
    for text in texts:
        match = _DAVIPLATA_AMOUNT.search(text)
        amount = normalize_colombian_amount(match.group(1)) if match else None
        if amount:
            return amount, "Cliente DaviPlata QR/Email" if re.search(r"\bqr\b", combined_norm) else "Cliente DaviPlata"
    return None


def normalize_colombian_amount(raw: str) -> Optional[Decimal]:
    cleaned = (raw or "").strip().replace(" ", "").rstrip(".,")
    if not cleaned:
        return None
    if "." in cleaned and "," in cleaned:
        # El último separador es el decimal: "120.500,50" y también "45,000.00"
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        cleaned = cleaned.replace(",", ".") if len(parts[-1]) == 2 else cleaned.replace(",", "")
    elif "." in cleaned:
        parts = cleaned.split(".")
        if len(parts[-1]) == 3:
            cleaned = cleaned.replace(".", "")
    try:
        value = Decimal(cleaned)
        return value.quantize(Decimal("0.01")) if value > 0 else None
    except Exception:
        return None


def parse_nequi_email(
    subject: str,
    sender: str,
    body: str,
    received_at: datetime,
) -> Optional[dict]:
    """
    Analiza correos entrantes de notificación Nequi / Nequi Negocios / DaviPlata.
    Retorna dict con amount_cop, sender_name, raw_notification, captured_at y provider, o None si no aplica.
    No comprueba la autenticidad del remitente: de eso se encarga is_authenticated_sender.
    """
    clean_subject = " ".join((subject or "").split()).strip()
    clean_sender = " ".join((sender or "").split()).strip()
    clean_body = " ".join((body or "").split()).strip()

    sender_norm = _strip_accents(clean_sender).lower()
    combined_norm = _strip_accents(f"{clean_subject} {clean_body}").lower()

    if _is_daviplata_email(sender_norm, combined_norm):
        found = _parse_daviplata_text(clean_subject, clean_body)
        if found is None:
            return None
        return {
            "amount_cop": found[0],
            "sender_name": found[1],
            "raw_notification": f"{clean_subject} | {clean_body}".strip(" |")[:950],
            "captured_at": received_at,
            "provider": PROVIDER_DAVIPLATA,
        }

    if not ("nequi" in sender_norm or "nequi" in combined_norm):
        return None

    if any(bad in combined_norm for bad in _EMAIL_NEGATIVE_KEYWORDS):
        return None

    combined = f"{clean_subject} | {clean_body}".strip(" |")
    snippet = combined[:950]

    for text in (clean_subject, clean_body, combined):
        m = _EMAIL_SENDER_AFTER_DE.search(text)
        if m:
            amount = normalize_colombian_amount(m.group(1))
            if amount is not None and amount > 0:
                name = m.group(2).strip().rstrip(".,!;:") or "Cliente Nequi"
                return {
                    "amount_cop": amount,
                    "sender_name": name,
                    "raw_notification": snippet,
                    "captured_at": received_at,
                    "provider": PROVIDER_NEQUI,
                }

        m2 = _EMAIL_SENDER_BEFORE_SENT.search(text)
        if m2:
            raw_name = m2.group(1).strip()
            if not raw_name.lower().startswith(("te ", "alguien ", "nequi ")):
                amount = normalize_colombian_amount(m2.group(2))
                if amount is not None and amount > 0:
                    return {
                        "amount_cop": amount,
                        "sender_name": raw_name.rstrip(".,!;:") or "Cliente Nequi",
                        "raw_notification": snippet,
                        "captured_at": received_at,
                        "provider": PROVIDER_NEQUI,
                    }

    for text in (clean_subject, clean_body, combined):
        m3 = _EMAIL_AMOUNT_ONLY.search(text)
        if m3:
            amount = normalize_colombian_amount(m3.group(1))
            if amount is not None and amount > 0:
                generic = "Cliente QR/Email" if "qr" in combined_norm else "Cliente Nequi"
                return {
                    "amount_cop": amount,
                    "sender_name": generic,
                    "raw_notification": snippet,
                    "captured_at": received_at,
                    "provider": PROVIDER_NEQUI,
                }

    return None
