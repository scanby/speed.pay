from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email import message_from_bytes
from email.message import EmailMessage, Message

import pytest

from app.application.use_cases import _csv_text
from app.domain.email_auth import is_authenticated_sender
from app.domain.entities import DepositTransaction
from app.domain.services import (
    extract_reference_code,
    find_cross_channel_duplicate,
    monto_a_letras,
    normalize_colombian_amount,
    parse_nequi_email,
)
from app.infrastructure.email_listener import _extract_email_body, _parse_email_date
from tests.helpers import MAIL, PUSH, SMS, T0, TEST


@pytest.mark.parametrize("raw,expected", [
    ("45,000.00", "45000.00"),
    ("45.000,00", "45000.00"),
    ("1,234,567.89", "1234567.89"),
    ("1.234.567,89", "1234567.89"),
    ("1.234.567", "1234567.00"),
    ("1,234,567", "1234567.00"),
    ("45.000", "45000.00"),
    ("45,000", "45000.00"),
    ("45,00", "45.00"),
    ("45.00", "45.00"),
    ("0,01", "0.01"),
    ("0.01", "0.01"),
    (" 12 500,50 ", "12500.50"),
    ("\t12500.5\n", "12500.50"),
    ("12.500.", "12500.00"),
    ("00024", "24.00"),
    ("-45.000", None),
    ("-0,01", None),
    ("0", None),
    ("-0.00", None),
    ("0,00", None),
    ("", None),
    ("  \t ", None),
    ("pago pendiente", None),
    ("123abc", None),
    ("NaN", None),
    ("Infinity", None),
    # El parser del correo separa los símbolos monetarios antes de normalizar la cifra.
    ("$45.000", None),
    ("COP 45.000", None),
])
def test_colombian_numeric_fragments(raw, expected):
    result = normalize_colombian_amount(raw)
    if expected is None:
        assert result is None
    else:
        assert isinstance(result, Decimal)
        assert result.as_tuple() == Decimal(expected).as_tuple()


@pytest.mark.parametrize("amount,expected", [
    ("0", "cero pesos"),
    ("1", "un peso"),
    ("15", "quince pesos"),
    ("21", "veintiún pesos"),
    ("26", "veintiséis pesos"),
    ("100", "cien pesos"),
    ("101", "ciento un pesos"),
    ("1000", "mil pesos"),
    ("21000", "veintiún mil pesos"),
    ("100000", "cien mil pesos"),
    ("1000000", "un millón de pesos"),
    ("2500000", "dos millones quinientos mil pesos"),
    ("999999999", "novecientos noventa y nueve millones novecientos noventa y nueve mil novecientos noventa y nueve pesos"),
    ("1000000000", "mil millones de pesos"),
    ("0.01", "cero pesos con un centavo"),
    ("1.15", "un peso con quince centavos"),
    ("100.99", "cien pesos con noventa y nueve centavos"),
    ("1000000.21", "un millón de pesos con veintiún centavos"),
])
def test_amount_spelling(amount, expected):
    assert monto_a_letras(Decimal(amount)) == expected


FROM_NEQUI = "notificaciones@nequi.com.co"


@pytest.mark.parametrize("subject,body,expected", [
    ("Nequi", "Recibiste $120.500,50 de María Pérez en tu Nequi.", ("120500.50", "María Pérez")),
    ("Recibiste COP 45,000.00", "", ("45000.00", "Cliente Nequi")),
    ("Nequi Negocios", "Pago con QR por $12.450,10 en tu negocio", ("12450.10", "Cliente QR/Email")),
    ("Nequi", "Laura Vélez te transfirió COP 7.550,35", ("7550.35", "Laura Vélez")),
    ("Nequi", "Recibiste $0,01 de Ana Díaz en tu Nequi.", ("0.01", "Ana Díaz")),
    ("", "", None),
    ("Nequi", "Información general sin importe", None),
    ("Nequi", "Enviaste $45.000 a Juan", None),
    ("Tu clave dinámica Nequi", "Recibiste un código de verificación 123456", None),
    ("Nequi", "Pago rechazado por $45.000", None),
    ("Nequi", "Recibiste $0,00 de Ana Díaz", None),
])
def test_parse_nequi_notification_variants(subject, body, expected):
    parsed = parse_nequi_email(subject, FROM_NEQUI, body, T0)
    if expected is None:
        assert parsed is None
    else:
        amount, sender = expected
        assert parsed is not None
        assert parsed["amount_cop"] == Decimal(amount)
        assert parsed["sender_name"] == sender
        assert parsed["captured_at"] == T0
        assert parsed["raw_notification"]


@pytest.mark.parametrize("html,expected", [
    ("<p>Recibiste <b>$25.000</b> de Ana Díaz en tu Nequi.</p>", Decimal("25000.00")),
    ('<img src="x" onerror="alert(1)"><p>Pago con QR por $7.005,25</p>', Decimal("7005.25")),
    ("<script>Recibiste $999.999 de Fantasma</script><p>Sin pagos</p>", None),
    ("<style>Recibiste $999.999</style><p>Sin pagos</p>", None),
    ("<head>Recibiste $999.999</head><p>Sin pagos</p>", None),
], ids=["pago-html", "atributo-script", "script-oculto", "estilo-oculto", "cabecera-oculta"])
def test_parse_html_only_email_uses_visible_text(html, expected):
    message = EmailMessage()
    message.set_content(html, subtype="html")
    body = _extract_email_body(message)
    parsed = parse_nequi_email("Nequi", FROM_NEQUI, body, T0)
    if expected is None:
        assert parsed is None
    else:
        assert parsed is not None
        assert parsed["amount_cop"] == expected
        assert "onerror" not in parsed["raw_notification"]


@pytest.mark.parametrize("date_header", ["", "fecha inválida", "32 Dec 2026 15:00:00 -0500",
                                          "Fri, 25 Dec 2026 99:00:00 +0000"])
def test_invalid_email_date_falls_back_to_current_utc(date_header):
    message = Message()
    message["Date"] = date_header
    before = datetime.now(timezone.utc)
    parsed = parse_nequi_email("Nequi", FROM_NEQUI, "Recibiste $1.000", _parse_email_date(message))
    assert parsed is not None
    assert parsed["captured_at"].tzinfo is timezone.utc
    assert before <= parsed["captured_at"] <= datetime.now(timezone.utc)


GOOD = "mx.google.com; dmarc=pass header.from=nequi.com.co"
FAIL = "mx.google.com; dmarc=fail header.from=nequi.com.co"


@pytest.mark.parametrize("senders,results,accepted", [
    ([FROM_NEQUI], [GOOD], True),
    ([FROM_NEQUI], [GOOD, FAIL], True),
    ([FROM_NEQUI], [FAIL, GOOD], False),
    ([FROM_NEQUI], [GOOD.replace("mx.google.com", "mx.fuera.test"), GOOD], False),
    ([FROM_NEQUI], ["mx.google.com; dkim=pass header.d=nequi.com.co; spf=fail"], True),
    ([FROM_NEQUI], ["mx.google.com; dkim=pass header.i=@nequi.com.co; spf=neutral"], True),
    ([FROM_NEQUI], ["mx.google.com; dkim=fail header.d=nequi.com.co; spf=pass smtp.mailfrom=nequi.com.co"], False),
    ([FROM_NEQUI], ["mx.google.com; dkim=pass header.d=fuera.test; spf=pass smtp.mailfrom=nequi.com.co"], False),
    ([FROM_NEQUI], [f"{GOOD}; dmarc=fail header.from=nequi.com.co"], False),
    ([FROM_NEQUI], ["mx.google.com; dmarc=pass header.from=fuera.test"], False),
    ([FROM_NEQUI], [], False),
    ([f'"{FROM_NEQUI}" <otro@fuera.test>'], [GOOD], False),
    (["avisos@malnequi.com.co"], [GOOD.replace("nequi.com.co", "malnequi.com.co")], False),
    (["avisos@nequi.com.co.fuera.test"], [GOOD.replace("nequi.com.co", "nequi.com.co.fuera.test")], False),
    (["avisos@sub.nequi.com.co"], [GOOD.replace("nequi.com.co", "sub.nequi.com.co")], True),
    ([FROM_NEQUI, FROM_NEQUI], [GOOD], False),
], ids=[
    "dmarc", "primera-positiva", "primera-negativa", "authserv-ajeno", "dkim-d", "dkim-i",
    "spf-solo", "dkim-ajeno", "dmarc-en-conflicto", "dmarc-desalineado", "sin-resultados",
    "from-spoof", "sufijo-sin-punto", "dominio-extranjero", "subdominio", "from-duplicado",
])
def test_email_authentication_uses_trusted_aligned_results(senders, results, accepted):
    headers = [*(f"From: {sender}" for sender in senders),
               *(f"Authentication-Results: {result}" for result in results)]
    message = message_from_bytes(("\r\n".join(headers) + "\r\n\r\n").encode())
    assert is_authenticated_sender(message, ("nequi.com.co", "nequi.com"), "mx.google.com") is accepted


@pytest.mark.parametrize("raw,expected", [
    ("Ref: m1234567", "M1234567"),
    ("Comprobante AB12345", "AB12345"),
    ("CÓDIGO # Z012345", "Z012345"),
    ("Movimiento- 1234567890123456", "1234567890123456"),
    ("Recibiste de Ana. M01234567.", "M01234567"),
    ("pago del 2026-12-26 por $25.000", None),
    ("Ref: 1234", None),
    ("Ref: 12345678901234567", None),
    ("Ref: ABCD12345", None),
    ("", None),
])
def test_extract_transaction_reference(raw, expected):
    assert extract_reference_code(raw) == expected


@pytest.mark.parametrize("source", [SMS, MAIL])
@pytest.mark.parametrize("base_source,account_id,existing_raw,incoming_raw,should_merge", [
    (PUSH, 1, "Ref M1234567", "Ref M1234568", False),
    (PUSH, 2, "Ref M1234567", "Ref M1234567", False),
    (PUSH, 1, "Ref M1234567", "Ref M1234567", True),
    (TEST, 1, "Prueba antigua", "Pago real", False),
    (TEST, 1, "Ref M1234567", "Ref M1234567", False),
], ids=["referencias-distintas", "cuentas-distintas", "misma-referencia", "manual-sin-ref", "manual-con-ref"])
def test_cross_channel_payment_identity(source, base_source, account_id, existing_raw, incoming_raw, should_merge):
    existing = DepositTransaction(
        id=10, idempotency_hash="aviso-viejo", account_id=1, account_alias="Caja",
        sender_name="Ana Díaz", amount_cop=Decimal("100.25"), amount_words="cien pesos",
        raw_notification=existing_raw, source=base_source, audio_filename=None, captured_at=T0,
        confirmed_channels=base_source.value,
    )
    match = find_cross_channel_duplicate(
        [existing], account_id=account_id, sender_name=existing.sender_name, amount_cop=existing.amount_cop,
        raw_notification=incoming_raw, source=source, captured_at=T0 + timedelta(seconds=15),
    )
    assert match is (existing if should_merge else None)


@pytest.mark.parametrize("value", ["=CMD|' /C calc'!A0", "+1+1", "-2+3", "@SUM(1+1)", "\t=1", "\r=1"])
def test_csv_external_text_neutralizes_spreadsheet_formula(value):
    assert _csv_text(value) == "'" + value
    assert _csv_text("Cliente Gómez") == "Cliente Gómez"
