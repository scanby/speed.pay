import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import app.application.use_cases as cases
import app.main as main
from app.infrastructure.security import derive_pos_client_code
from tests.helpers import MAIL, PUSH, SMS, T0, ingest, notice

HEALTHY = {"nequi_installed": True, "nequi_enabled": True, "nequi_force_stopped": False, "nequi_battery_unrestricted": True}


@pytest.fixture
def beat(client, api_token):
    def send(device_id="tel", alias="Caja", **extra):
        res = client.post("/api/devices/heartbeat", headers={"X-Api-Token": api_token}, json={
            "device_id": device_id, "account_alias": alias, "listener_enabled": True, "listener_connected": True, **extra,
        })
        assert res.status_code == 200, res.text
        return health(client)

    return send


def health(client):
    body = client.get("/api/health").json()
    return body["nequi_health_state"], body["health_warnings"]


def pay(sessions, source, seconds_ago=0, **fields):
    now = datetime.now(timezone.utc)
    fields.setdefault("raw", f"aviso {source.value} {now.timestamp()}")
    asyncio.run(ingest(sessions, notice(source, seconds=(now - T0).total_seconds() - seconds_ago, **fields)))


def let_time_pass(seconds):
    for dev in cases.device_registry.list_devices():
        if dev.push_missing_since:
            dev.push_missing_since -= timedelta(seconds=seconds)


def test_old_apps_without_telemetry_are_accepted(beat):
    assert beat() == ("unknown", [])


@pytest.mark.parametrize("extra,state,text", [
    ({}, "optimal", None),
    ({"nequi_force_stopped": True}, "critical", "detenido"),
    ({"nequi_enabled": False}, "critical", "deshabilitado"),
    ({"nequi_installed": False}, "critical", "no está instalado"),
    ({"nequi_battery_unrestricted": False}, "warning", "restricción de batería"),
    ({"power_save_mode": True}, "warning", "ahorro de batería"),
    ({"data_saver_enabled": True}, "warning", "ahorro de datos"),
    ({"nequi_push_suspected_asleep": True}, "warning", "suspendido"),
    # Sin poder saber si está detenido no se afirma que esté bien
    ({"nequi_force_stopped": None}, "unknown", None),
])
def test_telemetry_sets_the_state(beat, extra, state, text):
    got, warnings = beat(**{**HEALTHY, **extra})
    assert got == state
    assert (text in warnings[0]) if text else warnings == []


def test_worst_phone_decides_and_is_named(beat):
    beat(**HEALTHY)
    state, warnings = beat("otro", "Caja 2", **{**HEALTHY, "nequi_force_stopped": True})
    assert state == "critical" and warnings[0].startswith("Caja 2: ")


def test_phone_without_signal_is_unknown(beat, client):
    beat(**{**HEALTHY, "nequi_force_stopped": True})
    cases.device_registry.list_devices()[0].last_seen_utc -= timedelta(minutes=5)
    assert health(client) == ("unknown", [])


@pytest.mark.parametrize("source", [SMS, MAIL])
def test_payment_without_push_is_noticed_and_push_clears_it(sessions, client, beat, source):
    beat(**HEALTHY)
    pay(sessions, source)
    assert health(client)[0] == "optimal"
    let_time_pass(61)
    # El latido siguiente no borra la sospecha
    assert beat(**HEALTHY)[0] == "warning"
    pay(sessions, PUSH, sender="Otra Persona", amount="5000")
    assert health(client)[0] == "optimal"


def test_push_before_or_shortly_after_is_healthy(sessions, client, beat):
    beat(**HEALTHY)
    pay(sessions, PUSH)
    pay(sessions, SMS)
    pay(sessions, SMS, amount="7000")
    pay(sessions, PUSH, amount="7000")
    let_time_pass(61)
    assert health(client)[0] == "optimal"


def test_late_mail_or_other_account_accuses_nobody(sessions, client, beat):
    beat(**HEALTHY)
    pay(sessions, MAIL, seconds_ago=1800)
    pay(sessions, SMS, alias="Caja 2")
    let_time_pass(61)
    assert health(client)[0] == "optimal"


def test_state_reaches_admin_and_live_screens(client, admin, beat):
    beat(**{**HEALTHY, "power_save_mode": True, "last_nequi_notification_at": "2026-12-26T15:00:00Z"})
    body = client.get("/api/admin/devices", headers={"Authorization": f"Bearer {admin['token']}"}).json()
    device = body["android_devices"][0]
    assert body["nequi_health_state"] == device["nequi_health_state"] == "warning"
    assert body["health_warnings"] == device["health_warnings"] != []
    assert device["power_save_mode"] and device["last_nequi_notification_at"] and not device["nequi_push_degraded"]
    ack = asyncio.run(main.socket_manager.sio.handlers["/"]["heartbeat_ping"]("sid", {}))
    assert (ack["status"], ack["nequi_health_state"]) == ("ok", "warning") and ack["health_warnings"]


def test_device_token_verification(client, api_token):
    url = "/api/devices/verify"
    good = client.get(url, headers={"X-Api-Token": api_token})
    assert good.status_code == 200 and good.json()["ok"] is True and {"app_version", "github_repo"} <= good.json().keys()
    assert client.get(url).status_code == client.get(url, headers={"X-Api-Token": "x"}).status_code == 401


def test_pos_credential_verification(client, admin, api_token):
    def status(headers=None, **params):
        return client.get("/api/pos/verify", headers=headers, params=params).status_code

    code = derive_pos_client_code(api_token)
    cookie = {"Cookie": f"nequipos_token={admin['token']}"}
    assert status({"X-Pos-Code": code.lower()}) == status(pos_code=code) == status(cookie) == 200
    assert status() == status({"X-Pos-Code": "mal"}) == status(pos_code="mal") == status({"X-Pos-Code": ""}) == 401
    assert status({"X-Pos-Code": api_token}) == status({"Cookie": "nequipos_token=x"}) == 401
    # Una sesión válida no disimula un código equivocado
    assert status({**cookie, "X-Pos-Code": "mal"}) == 401
    client.patch(f"/api/admin/users/{admin['user']['id']}/password", json={"new_password": "otra-clave"},
                 headers={"Authorization": f"Bearer {admin['token']}"})
    assert status(cookie) == 401
