import asyncio
import sqlite3
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine

import app.application.use_cases as cases
import app.infrastructure.database as database
from app.domain.entities import UserRole
from app.infrastructure.database import AuditLogModel, DepositNoticeModel, DepositTransactionModel
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from tests.helpers import MAIL, PUSH, SMS, T0, TEST, Screens, Voice, ingest, notice, payments, use_cases


def run(*coros):
    async def all_and_background():
        results = [await c for c in coros]
        while cases._background_tasks:
            await asyncio.gather(*cases._background_tasks)
        return results

    return asyncio.run(all_and_background())


def test_same_reference_much_later_is_the_same_payment(sessions):
    raw = "Pago recibido Ref: M1000001"
    run(ingest(sessions, notice(raw=raw)), ingest(sessions, notice(MAIL, raw=raw + " por correo", seconds=1860)))
    assert len(payments(sessions)) == 1


def test_reference_learned_from_the_second_channel_is_remembered(sessions):
    run(
        ingest(sessions, notice()),
        ingest(sessions, notice(SMS, raw="Pago Ref: M1000001", seconds=5)),
        ingest(sessions, notice(MAIL, raw="Correo Ref: M1000001", seconds=1860)),
        ingest(sessions, notice(MAIL, raw="Otro Ref: M2000002", seconds=20)),
    )
    assert len(payments(sessions)) == 2


def test_resent_notice_of_the_second_channel_is_recognized(sessions):
    sms = notice(SMS, "Cliente QR/SMS", seconds=10)
    run(ingest(sessions, notice()), ingest(sessions, sms), ingest(sessions, sms))
    assert len(payments(sessions)) == 1


def test_more_than_twenty_equal_payments_still_match_their_second_channel(sessions):
    run(*(ingest(sessions, notice(sender=f"Persona {i:02d}", seconds=i)) for i in range(30)))
    run(ingest(sessions, notice(SMS, "Persona 00", seconds=2)))
    assert len(payments(sessions)) == 30


def test_device_test_is_not_a_payment_and_absorbs_nothing(sessions):
    screens, voice = Screens(), Voice()
    now = datetime.now(timezone.utc)
    device_test = notice(TEST, "Prueba Dispositivo Android", amount="15000").model_copy(update={"captured_at": now})
    real = notice(SMS, "Cliente QR/SMS", amount="15000").model_copy(update={"captured_at": now})
    run(ingest(sessions, device_test, voice, screens), ingest(sessions, real))
    with use_cases(sessions) as uc:
        today = uc.get_today_for_role(UserRole.ADMIN)
    assert (today.count, today.total_cop, today.items[0].source) == (1, "15000.00", SMS)
    assert all(payload["is_test"] for _, payload in screens.events)
    assert "no es un pago" in voice.phrases[0]


def test_old_test_payments_are_kept_but_not_counted(sessions):
    first, second = run(ingest(sessions, notice()), ingest(sessions, notice(raw="otro", seconds=30)))
    with sessions() as db:
        db.get(DepositTransactionModel, first.id).source = TEST.value
        db.get(DepositTransactionModel, first.id).confirmed_channels = TEST.value
        # Esta prueba absorbió un SMS real: excluirla borraría un pago del informe
        db.get(DepositTransactionModel, second.id).source = TEST.value
        db.get(DepositTransactionModel, second.id).confirmed_channels = f"{TEST.value},{SMS.value}"
        db.commit()
        assert db.query(DepositTransactionModel).count() == 2
    assert [p.id for p in payments(sessions)] == [second.id]


@pytest.mark.parametrize("source,actor", [(MAIL, "EMAIL_IMAP"), (PUSH, "ANDROID_AGENT")])
def test_audit_names_the_real_channel_and_mail_invents_no_phone(sessions, source, actor):
    run(ingest(sessions, notice(source)))
    with sessions() as db:
        assert db.query(AuditLogModel).filter_by(action="DEPOSIT_INGESTED").one().actor_username == actor
    assert cases.device_registry.summarize_overall()["total_known"] == 0


def test_payment_does_not_claim_the_phone_is_listening(sessions):
    cases.device_registry.record_heartbeat(
        device_id="a", device_model="m", account_alias="Caja", ip_address="10.0.0.2", app_version="1",
        listener_enabled=True, listener_connected=False, battery_unrestricted=True, pending_queue_count=0,
    )
    run(ingest(sessions, notice()))
    assert cases.device_registry.summarize_overall()["state"] == "warning"


def test_payment_and_audit_survive_a_broken_broadcast(sessions):
    assert run(ingest(sessions, notice(), screens=Screens(broken=True)))[0] is not None
    with sessions() as db:
        assert db.query(AuditLogModel).filter_by(action="DEPOSIT_INGESTED").count() == 1


def test_nothing_is_saved_if_the_audit_cannot_be(sessions, monkeypatch):
    import app.infrastructure.repositories_impl as repo

    monkeypatch.setattr(repo, "_audit_row", lambda _log: AuditLogModel(actor_username=None))
    with pytest.raises(Exception):
        run(ingest(sessions, notice()))
    with sessions() as db:
        assert db.query(DepositTransactionModel).count() == db.query(DepositNoticeModel).count() == 0


def test_cached_voice_goes_with_the_notice(sessions):
    screens = Screens()
    run(ingest(sessions, notice(), Voice(cached="listo.mp3"), screens))
    [(name, payload)] = screens.events
    assert payload["audio_url"].endswith("/listo.mp3") and not payload["tts_pending"]


def test_uncached_voice_never_delays_the_notice(sessions):
    screens = Screens()
    run(ingest(sessions, notice(), Voice(), screens))
    (_, first), (name, audio) = screens.events
    assert first["tts_pending"] and first["audio_url"] is None
    assert name == "deposit_audio_ready" and audio["id"] == first["id"]
    assert audio["audio_url"].endswith("/nuevo.mp3")
    assert payments(sessions)[0].audio_url == audio["audio_url"]


@pytest.mark.parametrize("result", [None, OSError("disco lleno")])
def test_failed_voice_asks_the_browser_to_speak(sessions, result):
    screens = Screens()
    run(ingest(sessions, notice(), Voice(result), screens))
    assert screens.events[1][1]["fallback_browser"] is True
    assert len(payments(sessions)) == 1


def test_disabled_voice_generates_nothing(sessions):
    from dataclasses import replace

    with sessions() as db:
        repo = SqlAlchemyConfigRepository(db)
        repo.save_settings(replace(repo.get_settings(), tts_enabled=False))
    screens, voice = Screens(), Voice()
    run(ingest(sessions, notice(), voice, screens))
    [(_, payload)] = screens.events
    assert not payload["tts_enabled"] and not payload["tts_pending"] and voice.phrases == []


def test_csv_text_cannot_become_a_formula(sessions):
    run(ingest(sessions, notice(sender='=HYPERLINK("http://x")', alias="+caja")))
    with use_cases(sessions) as uc:
        row = uc.export_csv(T0.date(), T0.date()).splitlines()[1]
    assert "'=HYPERLINK" in row and "'+caja" in row


def test_database_from_a_previous_version_is_upgraded(tmp_path, monkeypatch):
    path = tmp_path / "vieja.db"
    with sqlite3.connect(path) as old:
        old.executescript(f"""
            CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64) NOT NULL, full_name VARCHAR(128) NOT NULL,
              password_hash VARCHAR(255) NOT NULL, role VARCHAR(16) NOT NULL, is_active BOOLEAN NOT NULL, created_at DATETIME NOT NULL);
            CREATE TABLE nequi_accounts (id INTEGER PRIMARY KEY, alias VARCHAR(80) NOT NULL, phone_number VARCHAR(20) NOT NULL,
              device_label VARCHAR(100) NOT NULL, is_active BOOLEAN NOT NULL, created_at DATETIME NOT NULL);
            CREATE TABLE deposit_transactions (id INTEGER PRIMARY KEY, idempotency_hash VARCHAR(64) NOT NULL UNIQUE,
              account_id INTEGER NOT NULL REFERENCES nequi_accounts(id), account_alias VARCHAR(80) NOT NULL, sender_name VARCHAR(160) NOT NULL,
              amount_cop NUMERIC(14,2) NOT NULL, amount_words VARCHAR(255) NOT NULL, raw_notification TEXT NOT NULL, source VARCHAR(32) NOT NULL,
              confirmed_channels VARCHAR(120) NOT NULL DEFAULT '', audio_filename VARCHAR(128), captured_at DATETIME NOT NULL, received_at DATETIME NOT NULL);
            INSERT INTO users VALUES (1,'ana','Ana','x','ADMIN',1,'2026-01-01 00:00:00.000000');
            INSERT INTO nequi_accounts VALUES (1,'Caja','300','tel',1,'2026-01-01 00:00:00.000000');
            INSERT INTO deposit_transactions VALUES (1,'hash-viejo',1,'Caja','Carlos Mendoza',20000,'veinte mil','Pago Ref: M1000001',
              'ANDROID_NOTIFICATION','ANDROID_NOTIFICATION',NULL,'{T0:%Y-%m-%d %H:%M:%S}.000000','{T0:%Y-%m-%d %H:%M:%S}.000000');
        """)
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        monkeypatch.setattr(database, "engine", engine)
        database.init_database()
        database.init_database()
        factory = database.sessionmaker(bind=engine, autoflush=False)
        monkeypatch.setattr(cases, "SessionLocal", factory)
        with factory() as db:
            assert db.get(database.UserModel, 1).token_version == 1
            assert db.query(DepositNoticeModel).one().reference_code == "M1000001"
        # El teléfono reintenta tras la actualización un aviso que el servidor viejo ya guardó
        assert run(ingest(factory, notice(raw="Pago Ref: M1000001"))) == [None]
        assert len(payments(factory)) == 1
    finally:
        engine.dispose()
