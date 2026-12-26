from datetime import datetime, timedelta
from decimal import Decimal

from app.domain.entities import DepositSource, DepositTransaction
from app.domain.services import (
    build_tts_phrase,
    compute_idempotency_hash,
    extract_reference_code,
    find_cross_channel_duplicate,
    merge_confirmed_channels,
    monto_a_letras,
)
from app.infrastructure.updater_service import parse_semver


def test_monto_a_letras_valores_colombia() -> None:
    assert monto_a_letras(Decimal("1")) == "un peso"
    assert monto_a_letras(Decimal("45000")) == "cuarenta y cinco mil pesos"
    assert monto_a_letras(Decimal("120500")) == "ciento veinte mil quinientos pesos"
    assert monto_a_letras(Decimal("1000000")) == "un millón de pesos"
    assert monto_a_letras(Decimal("2350800")) == "dos millones trescientos cincuenta mil ochocientos pesos"
    assert build_tts_phrase(Decimal("45000")) == "Pago por el valor de cuarenta y cinco mil pesos"


def test_idempotency_hash_identifica_el_aviso_no_el_monto() -> None:
    t1 = datetime(2026, 5, 10, 14, 20, 10, 123000)
    raw = "Recibiste $45.000 de Carlos Mendoza"
    base = compute_idempotency_hash(1, DepositSource.ANDROID_NOTIFICATION, "Carlos  Mendoza ", Decimal("45000.00"), t1, raw)
    retry = compute_idempotency_hash(1, DepositSource.ANDROID_NOTIFICATION, "carlos mendoza", Decimal("45000"), t1, raw)
    second_payment = compute_idempotency_hash(
        1, DepositSource.ANDROID_NOTIFICATION, "carlos mendoza", Decimal("45000"), t1 + timedelta(seconds=5), raw
    )
    assert base == retry
    assert base != second_payment


def test_cross_channel_dedup_matches_push_and_sms_generic_sender() -> None:
    base_time = datetime(2026, 12, 18, 15, 0, 10)
    push_tx = DepositTransaction(
        id=10,
        idempotency_hash="abc",
        account_id=1,
        account_alias="Caja Principal",
        sender_name="Carlos Mendoza",
        amount_cop=Decimal("25000.00"),
        amount_words="veinticinco mil pesos",
        raw_notification="Carlos Mendoza te envió $25.000",
        source=DepositSource.ANDROID_NOTIFICATION,
        audio_filename=None,
        captured_at=base_time,
        confirmed_channels="ANDROID_NOTIFICATION",
    )

    sms_match = find_cross_channel_duplicate(
        [push_tx],
        account_id=1,
        sender_name="Cliente QR/SMS",
        amount_cop=Decimal("25000"),
        raw_notification="Nequi: Recibiste un pago de $25.000 en tu QR Negocios.",
        source=DepositSource.ANDROID_SMS,
        captured_at=base_time + timedelta(seconds=35),
        window_seconds=180,
    )
    assert sms_match is not None
    assert sms_match.id == 10
    assert (
        merge_confirmed_channels(sms_match.confirmed_channels, sms_match.source, DepositSource.ANDROID_SMS)
        == "ANDROID_NOTIFICATION,ANDROID_SMS"
    )


def test_cross_channel_dedup_respects_distinct_reference_and_same_channel_customers() -> None:
    base_time = datetime(2026, 12, 18, 15, 0, 10)
    tx1 = DepositTransaction(
        id=11,
        idempotency_hash="def",
        account_id=1,
        account_alias="Caja Principal",
        sender_name="Juan Perez",
        amount_cop=Decimal("20000.00"),
        amount_words="veinte mil pesos",
        raw_notification="Nequi: Recibiste $20.000 de Juan Perez Ref: M1000001",
        source=DepositSource.ANDROID_NOTIFICATION,
        audio_filename=None,
        captured_at=base_time,
        confirmed_channels="ANDROID_NOTIFICATION",
    )

    # Misma referencia -> duplicado incluso fuera de ventana corta
    assert extract_reference_code("Nequi Ref: M1000001 pago") == "M1000001"
    same_ref = find_cross_channel_duplicate(
        [tx1],
        account_id=1,
        sender_name="Cliente Nequi",
        amount_cop=Decimal("20000.00"),
        raw_notification="SMS Nequi pago $20.000 Ref M1000001",
        source=DepositSource.ANDROID_SMS,
        captured_at=base_time + timedelta(minutes=12),
        window_seconds=180,
    )
    assert same_ref is not None

    # Diferente referencia -> NO es duplicado
    diff_ref = find_cross_channel_duplicate(
        [tx1],
        account_id=1,
        sender_name="Juan Perez",
        amount_cop=Decimal("20000.00"),
        raw_notification="SMS Nequi pago $20.000 Ref M9999999",
        source=DepositSource.ANDROID_SMS,
        captured_at=base_time + timedelta(seconds=15),
        window_seconds=180,
    )
    assert diff_ref is None

    # Mismo canal, distinto remitente, sin referencia -> NO es duplicado
    distinct_customer = find_cross_channel_duplicate(
        [tx1],
        account_id=1,
        sender_name="Maria Gomez",
        amount_cop=Decimal("20000.00"),
        raw_notification="Maria Gomez te envió $20.000",
        source=DepositSource.ANDROID_NOTIFICATION,
        captured_at=base_time + timedelta(seconds=20),
        window_seconds=180,
    )
    assert distinct_customer is None


def test_email_parser_and_three_channel_dedup() -> None:
    from app.domain.services import parse_nequi_email

    dt = datetime(2026, 12, 18, 16, 0, 0)
    parsed = parse_nequi_email(
        subject="Nequi - Pago recibido por $55.000",
        sender="notificaciones@nequi.com.co",
        body="Recibiste un pago de $55.000 de Camila Torres en tu QR Negocios. Ref: M77889900",
        received_at=dt,
    )
    assert parsed is not None
    assert parsed["amount_cop"] == Decimal("55000.00")
    assert parsed["sender_name"] == "Camila Torres"

    # Ignora salidas y correos de seguridad
    assert parse_nequi_email(
        subject="Nequi - Enviaste plata",
        sender="notificaciones@nequi.com.co",
        body="Enviaste $55.000 a Pedro",
        received_at=dt,
    ) is None
    assert parse_nequi_email(
        subject="Tu clave dinámica Nequi",
        sender="notificaciones@nequi.com.co",
        body="Tu código de verificación es 998811",
        received_at=dt,
    ) is None

    # Deduplicación de 3 canales (Push -> SMS -> Email)
    tx = DepositTransaction(
        id=20,
        idempotency_hash="xyz",
        account_id=1,
        account_alias="Caja Principal",
        sender_name="Camila Torres",
        amount_cop=Decimal("55000.00"),
        amount_words="cincuenta y cinco mil pesos",
        raw_notification="Camila Torres te envió $55.000 Ref: M77889900",
        source=DepositSource.ANDROID_NOTIFICATION,
        audio_filename=None,
        captured_at=dt,
        confirmed_channels="ANDROID_NOTIFICATION,ANDROID_SMS",
    )
    email_dup = find_cross_channel_duplicate(
        [tx],
        account_id=1,
        sender_name=parsed["sender_name"],
        amount_cop=parsed["amount_cop"],
        raw_notification=parsed["raw_notification"],
        source=DepositSource.EMAIL_IMAP,
        captured_at=dt + timedelta(seconds=60),
        window_seconds=180,
    )
    assert email_dup is not None
    assert (
        merge_confirmed_channels(email_dup.confirmed_channels, email_dup.source, DepositSource.EMAIL_IMAP)
        == "ANDROID_NOTIFICATION,ANDROID_SMS,EMAIL_IMAP"
    )


def test_semver_version_comparison() -> None:
    assert parse_semver("v1.2.0") > parse_semver("1.0.0")
    assert parse_semver("1.0.10") > parse_semver("1.0.2")
    assert parse_semver("v1.0.0") == parse_semver("1.0.0")
