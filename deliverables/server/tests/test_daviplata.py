"""DaviPlata: convive con Nequi sin mezclar pagos ni aceptar correos falsos."""
import asyncio
import csv
from contextlib import closing
import io
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine

import app.application.use_cases as cases
import app.infrastructure.database as database
import app.main as main
from app.domain.entities import DepositTransaction
from app.domain.services import (
    build_tts_phrase,
    compute_idempotency_hash,
    find_cross_channel_duplicate,
    is_generic_sender,
    parse_nequi_email,
)
from app.infrastructure.config import Settings
from app.infrastructure.email_listener import EmailImapService
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from helpers import MAIL, PUSH, SMS, T0, TEST, Screens, Voice, ingest, notice, payments, use_cases
from test_migrations_and_compat import LEGACY_SCHEMA

FROM_DAVI = "DaviPlata <notificaciones@davivienda.com>"


def wallet(provider, **kwargs):
    return notice(**kwargs).model_copy(update={"provider": provider})


def davi(**kwargs):
    return wallet("DAVIPLATA", **kwargs)


def send(sessions, *items, **doubles):
    return [asyncio.run(ingest(sessions, item, **doubles)) for item in items]


def body(**changes):
    now = datetime.now(timezone.utc).isoformat()
    return {"account_alias": "Caja", "sender_name": "Ana Ruiz", "amount_cop": "20000",
            "raw_notification": "Te pasaron $20.000", "captured_at": now, **changes}


# --- Ingesta ---------------------------------------------------------------

@pytest.mark.parametrize("sent,stored", [
    ({}, "NEQUI"), ({"provider": "NEQUI"}, "NEQUI"), ({"provider": " DaviPlata "}, "DAVIPLATA"),
])
def test_ingest_stores_the_wallet(client, api_token, sent, stored):
    res = client.post("/api/deposits/ingest", json=body(**sent), headers={"X-Api-Token": api_token})
    assert res.status_code in (200, 201)
    assert res.json()["provider"] == stored


@pytest.mark.parametrize("provider", ["BANCOLOMBIA", "", None, 7])
def test_unknown_wallet_is_rejected(client, api_token, sessions, provider):
    res = client.post("/api/deposits/ingest", json=body(provider=provider), headers={"X-Api-Token": api_token})
    assert res.status_code == 422
    assert payments(sessions) == []


def test_screens_receive_the_wallet_and_its_own_phrase(sessions):
    screens = Screens()

    async def scenario():
        await ingest(sessions, davi(), Voice(), screens)
        await asyncio.gather(*cases._background_tasks)

    asyncio.run(scenario())
    assert [name for name, _ in screens.events] == ["new_deposit", "deposit_audio_ready"]
    for _, payload in screens.events:
        assert (payload["provider"], payload["tts_phrase"]) == ("DAVIPLATA", "Aviso DaviPlata: veinte mil pesos.")


def test_phrases():
    assert build_tts_phrase(Decimal("20000")) == "Pago por el valor de veinte mil pesos"
    assert build_tts_phrase(Decimal("20000"), "NEQUI") == "Pago por el valor de veinte mil pesos"
    assert build_tts_phrase(Decimal("20000"), "DAVIPLATA") == "Aviso DaviPlata: veinte mil pesos."


def test_a_daviplata_test_is_not_a_payment(sessions):
    dto, = send(sessions, davi(source=TEST))
    assert dto.is_test and dto.provider == "DAVIPLATA" and "prueba" in dto.tts_phrase
    assert payments(sessions) == []


# --- Deduplicación ---------------------------------------------------------

@pytest.mark.parametrize("first,second", [("NEQUI", "DAVIPLATA"), ("DAVIPLATA", "NEQUI")])
@pytest.mark.parametrize("sources", [(PUSH, PUSH), (PUSH, SMS), (SMS, MAIL)])
@pytest.mark.parametrize("raw", ["Pago recibido", "Pago Ref: M1000001"])
def test_two_wallets_are_always_two_payments(sessions, first, second, sources, raw):
    a, b = send(sessions, wallet(first, source=sources[0], raw=raw), wallet(second, source=sources[1], raw=raw))
    assert a and b and a.id != b.id
    assert sorted(p.provider for p in payments(sessions)) == ["DAVIPLATA", "NEQUI"]


def test_daviplata_channels_of_one_payment_are_merged(sessions):
    saved = send(
        sessions, davi(), davi(),
        davi(source=SMS, sender="Cliente DaviPlata QR/SMS", seconds=20),
        davi(source=MAIL, sender="Cliente DaviPlata QR/Email", seconds=60),
    )
    assert [bool(x) for x in saved] == [True, False, False, False]
    paid, = payments(sessions)
    assert set(paid.confirmed_channels) == {PUSH.value, SMS.value, MAIL.value}


def test_notice_joins_the_payment_of_its_own_wallet(sessions):
    nequi, daviplata = send(sessions, notice(), davi(seconds=1))
    assert send(sessions, davi(source=SMS, seconds=1), notice(source=MAIL, seconds=2)) == [None, None]
    channels = {p.id: p.confirmed_channels for p in payments(sessions)}
    assert channels == {nequi.id: [PUSH.value, MAIL.value], daviplata.id: [PUSH.value, SMS.value]}


def test_domain_matcher_separates_wallets():
    paid = DepositTransaction(
        id=1, idempotency_hash="x", account_id=1, account_alias="Caja", sender_name="Ana", amount_cop=Decimal("20000"),
        amount_words="", raw_notification="Ref: M1000001", source=PUSH, audio_filename=None, captured_at=T0,
        provider="DAVIPLATA",
    )
    args = dict(account_id=1, sender_name="Ana", amount_cop=Decimal("20000"), raw_notification="Ref: M1000001",
                source=SMS, captured_at=T0)
    assert find_cross_channel_duplicate([paid], **args) is None
    assert find_cross_channel_duplicate([paid], **args, provider="DAVIPLATA") is paid


def test_nequi_fingerprint_does_not_change():
    args = (1, PUSH, "Carlos", Decimal("20000"), T0, "Pago")
    # Calculada con la versión anterior a DaviPlata: si cambia, los avisos ya guardados se duplicarían
    assert compute_idempotency_hash(*args) == compute_idempotency_hash(*args, provider="NEQUI") == "2b97328906dedd560b3c230433e1e9f813673e06a3ae6d2ee8d6925f060057de"
    assert compute_idempotency_hash(*args, provider="DAVIPLATA") != compute_idempotency_hash(*args)


def test_daviplata_does_not_affect_the_nequi_push_watchdog(sessions):
    registry = cases.device_registry
    calls = []
    registry.record_push = lambda *a: calls.append("push")
    registry.expect_push = lambda *a: calls.append("expect")
    send(sessions, davi(), davi(source=SMS, seconds=900))
    assert calls == []
    send(sessions, notice(), notice(source=SMS, seconds=900))
    assert calls == ["push", "expect"]


# --- Correo ----------------------------------------------------------------

@pytest.mark.parametrize("text,amount,sender", [
    ("Le han abonado $50.000 a su DaviPlata el 26/12/2026.", "50000", "Cliente DaviPlata"),
    ("Ha recibido una transferencia por Transfiya por valor de $35.000.", "35000", "Cliente DaviPlata"),
    ("Ha recibido $35.000 de Ana Ruiz en su DaviPlata.", "35000", "Ana Ruiz"),
    ("Juan Pérez te pasó $12.500,50 a tu DaviPlata", "12500.50", "Juan Pérez"),
    ("Juan Perez te paso $12.500", "12500", "Juan Perez"),
    ("Te pasaron $40.000 en tu DaviPlata", "40000", "Cliente DaviPlata"),
    ("Recibiste un pago QR por $18.000 en tu DaviPlata", "18000", "Cliente DaviPlata QR/Email"),
    ("Abono a tu DaviPlata por $60.000", "60000", "Cliente DaviPlata"),
    ("Transfiya recibida por COP 9.000", "9000", "Cliente DaviPlata"),
    ("Le han abonado $50.000 a su DaviPlata. Más información en https://www.daviplata.com/ayuda", "50000", "Cliente DaviPlata"),
])
def test_income_mails(text, amount, sender):
    parsed = parse_nequi_email("DaviPlata", FROM_DAVI, text, T0)
    assert parsed is not None
    assert (parsed["amount_cop"], parsed["sender_name"], parsed["provider"]) == (Decimal(amount), sender, "DAVIPLATA")


@pytest.mark.parametrize("text", [
    "Pasaste $40.000 a Juan",
    "Transferiste $40.000 desde tu DaviPlata",
    "Pago QR por $40.000 desde su DaviPlata",
    "Usa este código para sacar plata: $40.000",
    "Te pasaron $40.000. Haz clic para aceptar",
    "Te pasaron $40.000. Ingresa aquí",
    "Te pasaron $40.000. Ingresa aqui",
    "Te pasaron $40.000 pero está retenida",
    "Dinero retenido: te pasaron $40.000",
    "Te pasaron $40.000 http://daviplata-premios.com",
    "Te pasaron $40.000 https://daviplata.com.estafa.co/x",
    "Te pasaron $40.000 https://daviplata.com@estafa.co",
    "Te pasaron $40.000 https://estafa.co\\@daviplata.com",
    "Te pasaron $40.000 www.estafa.co",
    "Te pasaron $40.000 bit.ly/abc",
    "Comprobante de abono 12345",
    "Conoce las novedades de DaviPlata",
])
def test_outgoing_and_scam_mails_are_rejected(text):
    assert parse_nequi_email("DaviPlata", FROM_DAVI, text, T0) is None


@pytest.mark.parametrize("sender,text,provider", [
    ("Nequi <n@nequi.com.co>", "Recibiste $20.000 de Ana Ruiz desde DaviPlata", "NEQUI"),
    (FROM_DAVI, "Recibiste $20.000 de Ana Ruiz desde Nequi", "DAVIPLATA"),
    ("Davivienda <b@davivienda.com>", "Le han abonado $20.000 a su cuenta de ahorros", None),
])
def test_the_sender_decides_the_wallet(sender, text, provider):
    parsed = parse_nequi_email("Aviso", sender, text, T0)
    assert (parsed and parsed["provider"]) == provider


def raw_mail(sender, auth):
    return (
        f"Authentication-Results: mx.google.com; {auth}\r\nFrom: {sender}\r\n"
        "Date: Sat, 26 Dec 2026 15:00:10 +0000\r\nSubject: DaviPlata\r\n\r\nTe pasaron $40.000 en tu DaviPlata"
    ).encode()


def test_only_authenticated_mail_reaches_the_register(sessions, monkeypatch):
    mails = {
        11: raw_mail("DaviPlata <x@gmail.com>", "dmarc=pass header.from=gmail.com"),
        12: raw_mail(FROM_DAVI, "dkim=fail; dmarc=fail header.from=davivienda.com"),
        13: raw_mail("DaviPlata <x@davivienda.com.co.estafa.co>", "dmarc=pass header.from=davivienda.com.co.estafa.co"),
        14: raw_mail(FROM_DAVI, "dkim=pass header.i=@davivienda.com; dmarc=pass header.from=davivienda.com"),
    }

    class Box:
        capabilities = ()

        def response(self, _code):
            return "UIDVALIDITY", [b"7"]

        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [" ".join(map(str, mails)).encode()]
            return "OK", [(b"", mails[int(args[0])])]

        def logout(self):
            return None

    monkeypatch.setattr(EmailImapService, "_open_ssl_connection", staticmethod(lambda *_a: Box()))
    monkeypatch.setattr(main.socket_manager, "broadcast_deposit", Screens().broadcast_deposit)
    with sessions() as db:
        repo = SqlAlchemyConfigRepository(db)
        cfg = repo.save_settings(replace(
            repo.get_settings(), email_enabled=True, email_username="u", email_password="p", email_last_uid=10,
            tts_enabled=False,
        ))
    read = EmailImapService.read_mailbox(cfg)
    assert [item["uid"] for item in read.items] == [14]
    asyncio.run(main._ingest_email_batch(cfg, read, Voice()))
    paid, = payments(sessions)
    assert (paid.provider, paid.amount_cop, paid.source) == ("DAVIPLATA", "40000.00", MAIL)


def test_default_domains_and_generic_names():
    domains = Settings.model_fields["NEQUI_EMAIL_DOMAINS"].default.split(",")
    assert domains == ["nequi.com.co", "nequi.com", "davivienda.com", "daviplata.com"]
    for name in ("Cliente DaviPlata", "Cliente DaviPlata QR/SMS", "Cliente DaviPlata QR/Email", "DaviPlata", "InfoDaviPlata"):
        assert is_generic_sender(name), name


# --- Informes y migración --------------------------------------------------

def test_metrics_by_wallet(sessions, client, admin):
    now = datetime.now(timezone.utc)
    for item, amount in ((notice(), "10000.10"), (davi(), "30000.05"), (davi(sender="Eva"), "0.05"), (davi(source=TEST), "999")):
        send(sessions, item.model_copy(update={"amount_cop": Decimal(amount), "captured_at": now}))
    res = client.get("/api/deposits/today", headers={"Authorization": f"Bearer {admin['token']}"}).json()
    assert res["metrics"]["by_provider"] == [
        {"provider": "DAVIPLATA", "count": 2, "total_cop": "30000.10"},
        {"provider": "NEQUI", "count": 1, "total_cop": "10000.10"},
    ]
    assert res["total_cop"] == "40000.20"


def test_csv_has_the_wallet_as_last_column(sessions):
    send(sessions, notice(), davi())
    with use_cases(sessions) as uc:
        rows = list(csv.DictReader(io.StringIO(uc.export_csv(T0.date(), T0.date()).lstrip("\ufeff"))))
    assert list(rows[0])[-1] == "Billetera"
    assert sorted(r["Billetera"] for r in rows) == ["DAVIPLATA", "NEQUI"]


def test_v0_1_16_payments_become_nequi_and_retries_are_recognized(tmp_path, monkeypatch):
    path = tmp_path / "v0116.db"
    stamp = f"{T0:%Y-%m-%d %H:%M:%S}.000000"
    with closing(sqlite3.connect(path)) as old:
        old.executescript(LEGACY_SCHEMA)
        old.execute("INSERT INTO nequi_accounts VALUES (1,'Caja','300','tel',1,?)", (stamp,))
        old.execute(
            "INSERT INTO deposit_transactions (id, idempotency_hash, account_id, account_alias, sender_name, amount_cop,"
            " amount_words, raw_notification, source, confirmed_channels, captured_at, received_at)"
            " VALUES (1,'viejo',1,'Caja','Carlos Mendoza',20000,'veinte mil pesos','Pago recibido',?,?,?,?)",
            (PUSH.value, PUSH.value, stamp, stamp),
        )
        old.commit()
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        monkeypatch.setattr(database, "engine", engine)
        database.init_database()
        database.init_database()
        factory = database.sessionmaker(bind=engine, autoflush=False)
        monkeypatch.setattr(cases, "SessionLocal", factory)
        assert [p.provider for p in payments(factory)] == ["NEQUI"]
        assert send(factory, notice()) == [None]
        assert send(factory, davi())[0].provider == "DAVIPLATA"
        assert len(payments(factory)) == 2
    finally:
        engine.dispose()
