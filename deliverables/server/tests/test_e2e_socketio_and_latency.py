import asyncio
import socket
import threading
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from time import monotonic

import httpx
import pytest
import socketio
import uvicorn
from fastapi.routing import APIRoute

import app.infrastructure.device_registry as presence
from app.infrastructure.config import settings
from app.infrastructure.database import DepositNoticeModel, DepositTransactionModel
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from app.infrastructure.security import derive_pos_client_code
from app.main import app, fastapi_app
from app.presentation import dependencies
from tests.helpers import MAIL, PUSH, SMS, TEST, notice


@pytest.fixture
def live_url(sessions):
    # Un socket ya reservado evita la carrera entre averiguar y ocupar el puerto.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        server = uvicorn.Server(uvicorn.Config(
            app, lifespan="off", loop="asyncio", access_log=False, log_level="warning",
            timeout_graceful_shutdown=3,
        ))
        errors = []

        def serve():
            try:
                server.run(sockets=[listener])
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 5
            while not server.started and thread.is_alive() and monotonic() < deadline:
                thread.join(0.01)
            assert server.started, f"Uvicorn no arrancó: {errors!r}"
            yield f"http://{host}:{port}"
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive(), "Uvicorn no terminó tras cerrar los clientes"
            assert not errors, errors


@pytest.fixture
def http(live_url):
    with httpx.Client(base_url=live_url, timeout=5, trust_env=False) as client:
        yield client


@pytest.fixture
def admin_jwt(http):
    response = http.post("/api/auth/setup", json={
        "username": "admin-e2e", "full_name": "Administración E2E", "password": "clave-admin-e2e",
    })
    assert response.status_code == 201, response.text
    token = response.json()["token"]
    assert http.cookies["nequipos_token"] == token
    return token


@pytest.fixture
def no_voice(sessions, api_token):
    with sessions() as db:
        cfg = SqlAlchemyConfigRepository(db)
        cfg.save_settings(replace(cfg.get_settings(), tts_enabled=False))


def _device_headers(api_token):
    return {"X-Api-Token": api_token}


def _payload(source=PUSH, *, ref=9000001, captured=None, **kwargs):
    fields = notice(source, raw=f"Pago Ref: M{ref}", **kwargs)
    return fields.model_copy(update={"captured_at": captured or datetime.now(timezone.utc)}).model_dump(mode="json")


@asynccontextmanager
async def _connected(url, client=None, **kwargs):
    client = client or socketio.AsyncClient(reconnection=False)
    try:
        await client.connect(url, transports=["websocket"], wait_timeout=3, **kwargs)
        yield client
    finally:
        await client.disconnect()


async def _heartbeat(client):
    ack = await client.call("heartbeat_ping", {}, timeout=2)
    assert ack["status"] == "ok"
    assert isinstance(ack["health_warnings"], list)
    assert ack["nequi_health_state"] in {"unknown", "optimal", "warning", "critical"}
    datetime.fromisoformat(ack["server_time"])
    return ack


def test_socketio_rejects_anonymous_and_acks_both_pos_credentials(live_url, admin_jwt, api_token):
    async def scenario():
        errors = []
        rejected = socketio.AsyncClient(reconnection=False)
        rejected.on("connect_error", errors.append)
        with pytest.raises(socketio.exceptions.ConnectionError):
            async with _connected(live_url, rejected):
                pytest.fail("El servidor aceptó un monitor sin credenciales")
        assert errors == [{"message": "unauthorized"}]

        async with (
            _connected(live_url, headers={"Cookie": f"nequipos_token={admin_jwt}"}) as browser,
            _connected(live_url, auth={"pos_code": derive_pos_client_code(api_token)}) as kiosk,
        ):
            browser_ack, kiosk_ack = await asyncio.gather(_heartbeat(browser), _heartbeat(kiosk))
            assert browser_ack["active_clients"] == kiosk_ack["active_clients"] == 2

    asyncio.run(scenario())


class SlowVoice:
    filename = "voz_ola25.mp3"
    # El servidor sirve el archivo de prueba tal cual. Solo se ejercita el transporte.
    audio = b"ID3\x04\x00\x00\x00\x00\x00\x00"

    def __init__(self, directory):
        self.directory = directory
        self.cache = {}
        self.syntheses = []

    def get_cached_audio(self, phrase, voice=None):
        return self.cache.get((phrase, voice))

    async def synthesize_deposit_phrase(self, phrase, tx_hash="", voice=None, local_only=False):
        self.syntheses.append((phrase, voice))
        await asyncio.sleep(1.2)
        (self.directory / self.filename).write_bytes(self.audio)
        self.cache[(phrase, voice)] = self.filename
        return self.filename


@pytest.fixture
def audio_dir(tmp_path, monkeypatch):
    directory = tmp_path / "audio"
    directory.mkdir()
    monkeypatch.setattr(settings, "AUDIO_DIR", str(directory))
    return directory


def test_uncached_and_cached_audio_arrive_without_blocking_ingest(
    live_url, api_token, audio_dir, monkeypatch,
):
    voice = SlowVoice(audio_dir)
    monkeypatch.setattr(dependencies, "_tts_singleton", voice)

    async def scenario():
        events = asyncio.Queue()
        client = socketio.AsyncClient(reconnection=False)
        client.on("new_deposit", lambda payload: events.put_nowait(("new_deposit", monotonic(), payload)))
        client.on(
            "deposit_audio_ready",
            lambda payload: events.put_nowait(("deposit_audio_ready", monotonic(), payload)),
        )
        headers = _device_headers(api_token)
        async with (
            httpx.AsyncClient(base_url=live_url, timeout=5, trust_env=False) as web,
            _connected(live_url, client, auth={"pos_code": derive_pos_client_code(api_token)}) as kiosk,
        ):
            await _heartbeat(kiosk)
            # Autenticación y socket HTTP calientes antes de medir.
            assert (await web.get("/api/devices/verify", headers=headers)).status_code == 200
            captured = datetime.now(timezone.utc)
            start = monotonic()
            first = await web.post("/api/deposits/ingest", headers=headers, json=_payload(captured=captured))
            elapsed = monotonic() - start
            assert first.status_code == 201, first.text
            assert elapsed < 0.4, f"POST sin caché tardó {elapsed:.3f} s"
            event, observed_at, new = await asyncio.wait_for(events.get(), 2)
            assert event == "new_deposit"
            assert observed_at - start < 0.4
            assert new["id"] == first.json()["id"]
            assert (new["audio_url"], new["tts_pending"], new["tts_enabled"]) == (None, True, True)

            event, ready_at, ready = await asyncio.wait_for(events.get(), 3)
            assert event == "deposit_audio_ready"
            assert ready_at - start >= 1.2
            assert ready["id"] == new["id"]
            signed = ready["audio_url"]
            assert signed.startswith("/static/audio/") and signed.endswith(f"/{voice.filename}")
            assert len(signed.strip("/").split("/")) == 4
            fetched = await web.get(signed)
            assert (fetched.status_code, fetched.content) == (200, voice.audio)

            second_payload = _payload(ref=9000002, captured=captured + timedelta(seconds=1))
            start = monotonic()
            second = await web.post("/api/deposits/ingest", headers=headers, json=second_payload)
            elapsed = monotonic() - start
            assert second.status_code == 201, second.text
            assert elapsed < 0.15, f"POST con caché tardó {elapsed:.3f} s"
            event, observed_at, cached = await asyncio.wait_for(events.get(), 2)
            assert event == "new_deposit"
            assert observed_at - start < 0.15, f"new_deposit con caché tardó {observed_at - start:.3f} s"
            assert cached["id"] == second.json()["id"] != new["id"]
            assert (cached["audio_url"], cached["tts_pending"], cached["tts_enabled"]) == (signed, False, True)
            assert second.json()["audio_url"] == signed
            assert len(voice.syntheses) == 1

    asyncio.run(scenario())


def test_audio_requires_signature_session_or_device_token_and_rejects_paths(
    http, live_url, admin_jwt, api_token, audio_dir,
):
    from app.infrastructure.security import signed_audio_url

    filename = "aviso.mp3"
    (audio_dir / filename).write_bytes(SlowVoice.audio)
    (audio_dir / "otro.txt").write_text("contenido ajeno", encoding="utf-8")
    (audio_dir.parent / "fuera.mp3").write_bytes(b"archivo fuera de audio")
    path = f"/static/audio/{filename}"
    cookie_audio = http.get(path)
    assert (cookie_audio.status_code, cookie_audio.content) == (200, SlowVoice.audio)
    with httpx.Client(base_url=live_url, timeout=5, trust_env=False) as anonymous:
        assert anonymous.get(path).status_code == 401
        plain = anonymous.get(path, headers=_device_headers(api_token))
        assert (plain.status_code, plain.content) == (200, SlowVoice.audio)
        signed = anonymous.get(signed_audio_url(filename))
        assert (signed.status_code, signed.content) == (200, SlowVoice.audio)
        assert anonymous.get(f"/static/audio/firma-invalida/{filename}").status_code == 403

    forbidden = (
        "/static/audio/../fuera.mp3",
        "/static/audio/%2e%2e/fuera.mp3",
        "/static/audio/%2e%2e%2ffuera.mp3",
        "/static/audio/otro.txt",
        signed_audio_url("otro.txt"),
    )
    for url in forbidden:
        response = http.get(url)
        assert response.status_code in (403, 404), (url, response.status_code, response.text)


def test_c3_verifies_only_the_credential_for_its_channel(http, admin_jwt, api_token):
    code = derive_pos_client_code(api_token)
    good_android = http.get("/api/devices/verify", headers=_device_headers(api_token))
    assert good_android.status_code == 200 and good_android.json()["ok"] is True
    assert http.get("/api/devices/verify", headers=_device_headers("token-incorrecto")).status_code == 401
    assert http.get("/api/devices/verify", headers=_device_headers(code)).status_code == 401
    assert http.get("/api/devices/verify", headers={"X-Pos-Code": code}).status_code == 401

    good_pos = http.get("/api/pos/verify", headers={"X-Pos-Code": code})
    assert good_pos.status_code == 200 and good_pos.json()["ok"] is True
    assert http.get("/api/pos/verify", headers={"X-Pos-Code": "codigo-incorrecto"}).status_code == 401
    assert http.get("/api/pos/verify").status_code == 200


def test_missing_push_warns_and_confirmation_clears_it(
    http, live_url, admin_jwt, api_token, no_voice, monkeypatch,
):
    class Clock(datetime):
        offset = timedelta(0)

        @classmethod
        def utcnow(cls):
            return datetime.utcnow() + cls.offset

    monkeypatch.setattr(presence, "datetime", Clock)
    headers = _device_headers(api_token)
    beat = http.post("/api/devices/heartbeat", headers=headers, json={
        "device_id": "tel-e2e", "account_alias": "Caja", "listener_enabled": True,
        "listener_connected": True, "battery_unrestricted": True, "nequi_installed": True,
        "nequi_enabled": True, "nequi_force_stopped": False, "nequi_battery_unrestricted": True,
        "sms_capture_enabled": True, "sms_permission_granted": True,
    })
    assert beat.status_code == 200 and beat.json()["device_status"] == "listening"

    async def scenario():
        async with (
            httpx.AsyncClient(base_url=live_url, timeout=5, trust_env=False) as web,
            _connected(live_url, auth={"pos_code": derive_pos_client_code(api_token)}) as kiosk,
        ):
            assert (await _heartbeat(kiosk))["nequi_health_state"] == "optimal"
            sms = _payload(SMS)
            payment = await web.post("/api/deposits/ingest", headers=headers, json=sms)
            assert payment.status_code == 201, payment.text

            Clock.offset = timedelta(seconds=61)
            ack = await _heartbeat(kiosk)
            assert ack["nequi_health_state"] == "warning" and ack["health_warnings"]
            admin_headers = {"Authorization": f"Bearer {admin_jwt}"}
            overview = await web.get("/api/admin/devices", headers=admin_headers)
            assert overview.status_code == 200, overview.text
            assert overview.json()["android_devices"][0]["nequi_push_degraded"] is True

            push = {**sms, "source": PUSH.value}
            confirmation = await web.post("/api/deposits/ingest", headers=headers, json=push)
            assert confirmation.status_code == 409, confirmation.text
            ack = await _heartbeat(kiosk)
            assert (ack["nequi_health_state"], ack["health_warnings"]) == ("optimal", [])
            overview = await web.get("/api/admin/devices", headers=admin_headers)
            assert overview.status_code == 200, overview.text
            assert overview.json()["android_devices"][0]["nequi_push_degraded"] is False

    asyncio.run(scenario())


def _today_at(hour):
    return datetime.combine(date.today(), time(hour)).astimezone()


def test_daily_decimal_metrics_display_settings_and_cashier_permissions(http, admin_jwt, api_token, no_voice):
    for ref, (source, alias, amount, hour) in enumerate([
        (PUSH, "Caja A", "10.01", 9),
        (SMS, "Caja A", "20.03", 9),
        (MAIL, "Caja B", "40.07", 16),
        (TEST, "Caja A", "1000.09", 16),
    ], start=9100001):
        row = _payload(source, ref=ref, alias=alias, amount=amount, captured=_today_at(hour))
        response = http.post("/api/deposits/ingest", headers=_device_headers(api_token), json=row)
        assert response.status_code == 201, response.text

    def today(client):
        response = client.get("/api/deposits/today")
        assert response.status_code == 200, response.text
        return response.json()

    initial = today(http)
    metrics = initial["metrics"]
    assert initial["count"] == metrics["deposit_count"] == 3
    assert Decimal(initial["total_cop"]) == Decimal("70.11")
    assert {key: Decimal(metrics[key]) for key in (
        "sales_total_cop", "average_ticket_cop", "max_deposit_cop", "min_deposit_cop",
    )} == {
        "sales_total_cop": Decimal("70.11"), "average_ticket_cop": Decimal("23.37"),
        "max_deposit_cop": Decimal("40.07"), "min_deposit_cop": Decimal("10.01"),
    }
    assert [(row["account_alias"], row["count"], Decimal(row["total_cop"])) for row in metrics["by_account"]] == [
        ("Caja B", 1, Decimal("40.07")), ("Caja A", 2, Decimal("30.04")),
    ]
    assert metrics["by_channel"] == {"push": 1, "sms": 1, "email": 1}
    assert [(row["hour"], row["count"], Decimal(row["total_cop"])) for row in metrics["hourly_totals"]] == [
        (9, 2, Decimal("30.04")), (16, 1, Decimal("40.07")),
    ]

    cashier_login = {"username": "cajero-e2e", "password": "clave-cajero-e2e"}
    created = http.post("/api/admin/users", json={**cashier_login, "full_name": "Cajera E2E"})
    assert created.status_code == 201, created.text
    with httpx.Client(base_url=http.base_url, timeout=5, trust_env=False) as cashier:
        login = cashier.post("/api/auth/login", json=cashier_login)
        assert login.status_code == 200 and login.json()["user"]["role"] == "CAJERO"
        for allowed in (False, True):
            changed = http.put("/api/admin/display-settings", json={"cashier_can_view_totals": allowed})
            assert changed.status_code == 200 and changed.json()["cashier_can_view_totals"] is allowed
            observed = today(cashier)
            assert observed["count"] == 3
            assert observed["metrics"] == (metrics if allowed else None)
            assert observed["total_cop"] == (initial["total_cop"] if allowed else None)
            assert today(http)["metrics"] == metrics

            for route in fastapi_app.routes:
                if isinstance(route, APIRoute) and route.path.startswith("/api/admin/"):
                    for method in route.methods:
                        url = route.path.replace("{user_id}", str(created.json()["id"]))
                        blocked = cashier.request(method, url, params={"is_active": "false"})
                        assert blocked.status_code == 403, (method, url, blocked.status_code, blocked.text)
            for path in ("/api/deposits/history", "/api/deposits/export"):
                day = date.today().isoformat()
                blocked = cashier.get(path, params={"start_date": day, "end_date": day})
                assert blocked.status_code == 403, (path, blocked.text)


def test_twenty_concurrent_http_notices_save_exact_payments(
    http, live_url, admin_jwt, api_token, no_voice, sessions, caplog,
):
    captured = _today_at(12)
    distinct = [
        _payload(ref=9200000 + i, amount=f"{10 + i}.17", alias=f"Caja {i % 2}", captured=captured)
        for i in range(9)
    ]
    channels = [
        _payload(source, ref=ref, amount=amount, captured=captured)
        for source in (PUSH, SMS, MAIL)
        for ref, amount in ((9300011, "100.31"), (9300012, "200.42"))
    ]
    batch = [*distinct[:5], *channels, *distinct]

    async def submit():
        headers = _device_headers(api_token)
        async with httpx.AsyncClient(
            base_url=live_url, timeout=10, trust_env=False,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
        ) as web:
            return await asyncio.gather(*(
                web.post("/api/deposits/ingest", headers=headers, json=row) for row in batch
            ))

    responses = asyncio.run(submit())
    assert len(responses) == 20
    diagnostics = " ".join([caplog.text, *(response.text for response in responses)])
    assert "database is locked" not in diagnostics.lower()
    assert Counter(response.status_code for response in responses) == {201: 11, 409: 9}, [
        (row["source"], row["raw_notification"], response.status_code, response.text)
        for row, response in zip(batch, responses)
    ]

    response = http.get("/api/deposits/today")
    assert response.status_code == 200, response.text
    today = response.json()
    assert today["count"] == today["metrics"]["deposit_count"] == 11
    assert Decimal(today["total_cop"]) == Decimal("428.26")
    assert len({item["id"] for item in today["items"]}) == 11
    for amount in ("100.31", "200.42"):
        [item] = [item for item in today["items"] if item["amount_cop"] == amount]
        assert set(item["confirmed_channels"]) == {PUSH.value, SMS.value, MAIL.value}
    with sessions() as db:
        assert db.query(DepositTransactionModel).count() == 11
        assert db.query(DepositNoticeModel).count() == 15
