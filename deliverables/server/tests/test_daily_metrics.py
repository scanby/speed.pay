"""Métricas de hoy: exactitud, permisos del cajero y conservación del ajuste."""
import asyncio
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine

import app.infrastructure.database as database
from app.application.dtos import DepositIngestIn, UpdateConfigIn, UpdateEmailConfigIn
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from app.presentation.dependencies import get_admin_use_cases
from helpers import MAIL, PUSH, SMS, TEST, ingest

SERVER = Path(__file__).resolve().parents[1]


def at(hour, minute=0):
    """Hora local de hoy: las métricas usan el día local del servidor."""
    return datetime.combine(date.today(), time(hour, minute)).astimezone(timezone.utc)


def pay(sessions, amount, when, source=PUSH, sender="Carlos Mendoza", alias="Caja", raw=None):
    item = DepositIngestIn(
        account_alias=alias, sender_name=sender, amount_cop=Decimal(amount),
        raw_notification=raw or f"Pago {sender} {amount} {when}", captured_at=when, source=source,
    )
    return asyncio.run(ingest(sessions, item))


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def admin_auth(admin):
    return bearer(admin["token"])


@pytest.fixture
def cashier_auth(client, admin_auth):
    body = {"username": "caja1", "full_name": "Caja Uno", "password": "clave-caja"}
    assert client.post("/api/admin/users", json=body, headers=admin_auth).status_code == 201
    token = client.post("/api/auth/login", json={"username": "caja1", "password": "clave-caja"}).json()["token"]
    client.cookies.clear()
    return bearer(token)


def today(client, auth):
    res = client.get("/api/deposits/today", headers=auth)
    assert res.status_code == 200
    return res.json()


def set_totals(client, auth, visible):
    return client.put("/api/admin/display-settings", json={"cashier_can_view_totals": visible}, headers=auth)


def test_metrics_are_exact(sessions, client, admin_auth):
    pay(sessions, "0.10", at(8, 5), sender="Ana Gil")
    pay(sessions, "0.20", at(8, 50), source=SMS, sender="Luis Paz")
    pay(sessions, "100.05", at(14, 0), source=MAIL, sender="Eva Ríos", alias="Bodega")
    pay(sessions, "999999", at(9, 0), source=TEST)

    data = today(client, admin_auth)
    metrics = data["metrics"]
    last = datetime.fromisoformat(metrics.pop("last_deposit_at").replace("Z", "+00:00"))

    assert last == at(14, 0)
    assert (data["count"], data["total_cop"]) == (3, "100.35")
    assert metrics == {
        "sales_total_cop": "100.35",
        "deposit_count": 3,
        "average_ticket_cop": "33.45",
        "max_deposit_cop": "100.05",
        "min_deposit_cop": "0.10",
        "by_account": [
            {"account_alias": "Bodega", "count": 1, "total_cop": "100.05"},
            {"account_alias": "Caja", "count": 2, "total_cop": "0.30"},
        ],
        "by_provider": [{"provider": "NEQUI", "count": 3, "total_cop": "100.35"}],
        "by_channel": {"push": 1, "sms": 1, "email": 1},
        "hourly_totals": [
            {"hour": 8, "count": 2, "total_cop": "0.30"},
            {"hour": 14, "count": 1, "total_cop": "100.05"},
        ],
    }


def test_average_rounds_half_up(sessions, client, admin_auth):
    pay(sessions, "0.01", at(8), sender="Ana Gil")
    pay(sessions, "0.02", at(9), sender="Luis Paz")
    assert today(client, admin_auth)["metrics"]["average_ticket_cop"] == "0.02"


def test_large_totals_keep_the_cents(sessions, client, admin_auth):
    amounts = ["99999999.99", "99999999.98", "0.01"]
    for i, amount in enumerate(amounts):
        pay(sessions, amount, at(8 + i), sender=f"Cliente {i}")
    assert today(client, admin_auth)["total_cop"] == str(sum(map(Decimal, amounts)))


def test_one_payment_seen_by_two_channels_is_one_sale(sessions, client, admin_auth):
    pay(sessions, "20000", at(8), raw="Pago Ref: M1000001")
    pay(sessions, "20000", at(8) + timedelta(seconds=5), source=SMS, raw="Pago recibido Ref: M1000001")
    metrics = today(client, admin_auth)["metrics"]
    assert (metrics["deposit_count"], metrics["sales_total_cop"]) == (1, "20000.00")
    assert metrics["by_channel"] == {"push": 1, "sms": 1, "email": 0}


def test_day_without_payments(client, admin_auth):
    data = today(client, admin_auth)
    assert (data["count"], data["total_cop"]) == (0, "0.00")
    assert data["metrics"] == {
        "sales_total_cop": "0.00", "deposit_count": 0, "average_ticket_cop": "0.00",
        "max_deposit_cop": "0.00", "min_deposit_cop": "0.00", "last_deposit_at": None,
        "by_account": [], "by_provider": [], "by_channel": {"push": 0, "sms": 0, "email": 0}, "hourly_totals": [],
    }


def test_admin_decides_whether_cashiers_see_totals(sessions, client, admin_auth, cashier_auth):
    pay(sessions, "20000", at(8))
    assert today(client, cashier_auth)["metrics"] == today(client, admin_auth)["metrics"]

    res = set_totals(client, admin_auth, False)
    assert (res.status_code, res.json()) == (200, {"cashier_can_view_totals": False, "kiosk_autologin_enabled": False})
    assert client.get("/api/admin/config", headers=admin_auth).json()["cashier_can_view_totals"] is False
    hidden = today(client, cashier_auth)
    assert (hidden["total_cop"], hidden["metrics"], hidden["count"], len(hidden["items"])) == (None, None, 1, 1)
    assert today(client, admin_auth)["total_cop"] == "20000.00"
    with sessions() as db:
        assert db.query(database.AuditLogModel).filter_by(action="UPDATE_DISPLAY_SETTINGS", actor_username="ana").count() == 1

    set_totals(client, admin_auth, True)
    assert today(client, cashier_auth)["total_cop"] == "20000.00"


def test_cashier_is_still_locked_out_of_admin_and_history(client, admin_auth, cashier_auth):
    set_totals(client, admin_auth, False)
    assert set_totals(client, cashier_auth, True).status_code == 403
    assert set_totals(client, {}, True).status_code == 401
    day = {"start_date": str(date.today()), "end_date": str(date.today())}
    for path in ("/api/admin/config", "/api/admin/users", "/api/deposits/history", "/api/deposits/export"):
        assert client.get(path, params=day, headers=admin_auth).status_code == 200, path
        assert client.get(path, params=day, headers=cashier_auth).status_code == 403, path
    assert today(client, cashier_auth)["metrics"] is None


def test_saving_other_settings_keeps_totals_hidden(sessions, client, admin_auth):
    set_totals(client, admin_auth, False)
    with sessions() as db:
        uc = get_admin_use_cases(db)
        uc.update_server_config(UpdateConfigIn(tts_enabled=False), "ana", "ip")
        uc.rotate_api_token("ana", "ip")
        uc.update_email_config(UpdateEmailConfigIn(email_folder="Pagos"), "ana", "ip")
        assert SqlAlchemyConfigRepository(db).get_settings().cashier_can_view_totals is False


def test_display_change_keeps_every_other_setting(sessions, client, admin_auth):
    def settings():
        with sessions() as db:
            row = vars(SqlAlchemyConfigRepository(db).get_settings()).copy()
        del row["updated_at"], row["cashier_can_view_totals"]
        return row

    with sessions() as db:
        SqlAlchemyConfigRepository(db).get_settings()  # Crea la fila
        row = db.get(database.SystemConfigModel, 1)
        row.email_password, row.email_last_uid, row.email_uidvalidity, row.server_port = "secreta", 57, "9", 8123
        db.commit()
    before = settings()
    set_totals(client, admin_auth, False)
    assert settings() == before


def test_existing_config_gains_the_setting_without_losing_data(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'vieja.db').as_posix()}")
    try:
        monkeypatch.setattr(database, "engine", engine)
        database.init_database()
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE system_config DROP COLUMN cashier_can_view_totals")
            conn.exec_driver_sql(
                "INSERT INTO system_config (id, api_token, server_port, tts_enabled, tts_voice, github_repo, auto_update_enabled,"
                " email_enabled, email_imap_host, email_imap_port, email_username, email_password, email_account_alias,"
                " email_poll_seconds, email_folder, email_last_uid, updated_at) VALUES (1, 'token-viejo', 8123, 1, 'voz', 'a/b', 1,"
                " 0, 'h', 993, 'u', 'p', 'Caja', 25, 'INBOX', 57, '2026-01-01 00:00:00.000000')"
            )
        database.init_database()
        with database.sessionmaker(bind=engine)() as db:
            repo = SqlAlchemyConfigRepository(db)
            cfg = repo.get_settings()
            assert (cfg.cashier_can_view_totals, cfg.api_token, cfg.email_last_uid) == (True, "token-viejo", 57)
            db.get(database.SystemConfigModel, 1).cashier_can_view_totals = False
            db.commit()
        database.init_database()  # Reiniciar no vuelve a mostrar los totales
        with database.sessionmaker(bind=engine)() as db:
            assert SqlAlchemyConfigRepository(db).get_settings().cashier_can_view_totals is False
    finally:
        engine.dispose()


def test_health_reports_server_time_in_utc(client):
    reported = datetime.fromisoformat(client.get("/api/health").json()["server_time"])
    assert reported.utcoffset() == timedelta(0)
    assert abs(datetime.now(timezone.utc) - reported) < timedelta(seconds=10)


@pytest.mark.parametrize("args", [["-m", "app.main"], ["app/main.py"]])
def test_server_starts_as_module_or_script(args):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    res = subprocess.run([sys.executable, *args, "--help"], cwd=SERVER, env=env, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0 and "usage" in res.stdout.lower(), res.stderr
