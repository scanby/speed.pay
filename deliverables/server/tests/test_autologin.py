"""Pruebas de autologin de caja kiosco (pos_code) y sesiones recordadas (remember_me)."""
from datetime import datetime, timezone
import asyncio
import socket as sockets
import threading
import time

import socketio
import uvicorn
from sqlalchemy import create_engine

import app.main as main
import app.infrastructure.database as database
from app.application.dtos import UpdateConfigIn, UpdateEmailConfigIn
from app.infrastructure.config import settings
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from app.infrastructure.security import decode_access_token
from app.infrastructure.socketio_manager import socket_manager
from app.presentation.dependencies import get_admin_use_cases
from app.presentation.socket_auth import authorize_pos_client, is_socket_auth_still_valid


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _enable_kiosk(client, admin_token: str, enabled: bool = True, cashier_totals: bool = True) -> dict:
    res = client.put(
        "/api/admin/display-settings",
        json={"cashier_can_view_totals": cashier_totals, "kiosk_autologin_enabled": enabled},
        headers=_bearer(admin_token),
    )
    assert res.status_code == 200
    return res.json()


def _pos_code(client, admin_token: str) -> str:
    res = client.get("/api/admin/config", headers=_bearer(admin_token))
    assert res.status_code == 200
    return res.json()["pos_client_code"]


def test_remember_me_extends_cookie_and_token_and_revokes_on_password_reset(client, admin):
    normal = client.post("/api/auth/login", json={"username": "ana", "password": "clave-larga"})
    assert normal.status_code == 200
    assert f"Max-Age={settings.JWT_EXPIRE_MINUTES * 60}" in normal.headers["set-cookie"]

    remembered = client.post(
        "/api/auth/login",
        json={"username": "ana", "password": "clave-larga", "remember_me": True},
    )
    assert remembered.status_code == 200
    expected_max_age = settings.JWT_REMEMBER_DAYS * 86400
    assert f"Max-Age={expected_max_age}" in remembered.headers["set-cookie"]
    token = remembered.json()["token"]
    claims = decode_access_token(token)
    ttl_seconds = claims["exp"] - claims["iat"]
    assert ttl_seconds == expected_max_age

    # Cambiar contraseña revoca la sesión recordada
    user_id = remembered.json()["user"]["id"]
    reset = client.patch(
        f"/api/admin/users/{user_id}/password",
        json={"new_password": "otra-clave-larga"},
        headers=_bearer(token),
    )
    assert reset.status_code == 200
    assert client.get("/api/auth/me", headers=_bearer(token)).status_code == 401


def test_kiosk_autologin_disabled_by_default_and_blocks_requests(client, admin):
    admin_token = admin["token"]
    status = client.get("/api/auth/status").json()
    assert status == {"requires_initial_setup": False, "kiosk_autologin_enabled": False}
    code = _pos_code(client, admin_token)
    res = client.post("/api/auth/kiosk-login", json={"pos_code": code})
    assert res.status_code == 403


def test_kiosk_autologin_requires_setup_first(client):
    res = client.post("/api/auth/kiosk-login", json={"pos_code": "AAAA-BBBB-CCCC-DDDD"})
    assert res.status_code == 403


def test_kiosk_autologin_flow_permissions_and_socketio(client, admin):
    admin_token = admin["token"]
    code = _pos_code(client, admin_token)
    _enable_kiosk(client, admin_token, True)
    assert client.get("/api/auth/status").json()["kiosk_autologin_enabled"] is True

    # Código inválido o vacío -> 401
    assert client.post("/api/auth/kiosk-login", json={"pos_code": "INVALIDO"}).status_code == 401
    assert client.post("/api/auth/kiosk-login", json={"pos_code": ""}).status_code == 401

    # Login por body
    res_body = client.post("/api/auth/kiosk-login", json={"pos_code": code.lower(), "pos_label": "Caja Norte"})
    assert res_body.status_code == 200
    assert f"Max-Age={settings.JWT_REMEMBER_DAYS * 86400}" in res_body.headers["set-cookie"]
    body_data = res_body.json()
    assert body_data["user"]["role"] == "CAJERO"
    assert body_data["user"]["username"] == "caja_kiosco"
    assert body_data["user"]["full_name"] == "Caja Norte"

    # Login por header X-Pos-Code
    res_hdr = client.post("/api/auth/kiosk-login", headers={"X-Pos-Code": code})
    assert res_hdr.status_code == 200
    kiosk_token = res_hdr.json()["token"]
    assert res_hdr.json()["user"]["role"] == "CAJERO"

    # Permisos: puede leer /me y /today, pero NO /admin/* ni /history ni /export
    assert client.get("/api/auth/me", headers=_bearer(kiosk_token)).status_code == 200
    assert client.get("/api/deposits/today", headers=_bearer(kiosk_token)).status_code == 200
    assert client.get("/api/admin/config", headers=_bearer(kiosk_token)).status_code == 403
    assert client.get("/api/admin/display-settings", headers=_bearer(kiosk_token)).status_code == 405
    assert client.put(
        "/api/admin/display-settings",
        json={"cashier_can_view_totals": True, "kiosk_autologin_enabled": False},
        headers=_bearer(kiosk_token),
    ).status_code == 403
    today = datetime.now(timezone.utc).date().isoformat()
    assert client.get(f"/api/deposits/history?start_date={today}&end_date={today}", headers=_bearer(kiosk_token)).status_code == 403
    assert client.get(f"/api/deposits/export?start_date={today}&end_date={today}", headers=_bearer(kiosk_token)).status_code == 403

    # Socket.IO acepta la cookie de sesión kiosco
    assert authorize_pos_client({"HTTP_COOKIE": f"nequipos_token={kiosk_token}"}, {}) == "caja_kiosco"


def test_kiosk_session_revoked_when_disabled_or_token_rotated(client, admin):
    admin_token = admin["token"]
    code = _pos_code(client, admin_token)
    _enable_kiosk(client, admin_token, True)
    t1 = client.post("/api/auth/kiosk-login", headers={"X-Pos-Code": code}).json()["token"]
    client.cookies.clear()
    assert client.get("/api/auth/me", headers=_bearer(t1)).status_code == 200

    # Desactivar revoca inmediatamente
    _enable_kiosk(client, admin_token, False)
    assert client.get("/api/auth/me", headers=_bearer(t1)).status_code == 401
    assert authorize_pos_client({"HTTP_COOKIE": f"nequipos_token={t1}"}, {}) is None

    # Reactivar y rotar api_token revoca inmediatamente
    _enable_kiosk(client, admin_token, True)
    t2 = client.post("/api/auth/kiosk-login", headers={"X-Pos-Code": code}).json()["token"]
    client.cookies.clear()
    assert client.get("/api/auth/me", headers=_bearer(t2)).status_code == 200
    rotated = client.post("/api/admin/config/rotate-token", headers=_bearer(admin_token))
    assert rotated.status_code == 200
    assert rotated.json()["kiosk_autologin_enabled"] is True
    assert client.get("/api/auth/me", headers=_bearer(t2)).status_code == 401
    assert client.post("/api/auth/kiosk-login", headers={"X-Pos-Code": code}).status_code == 401


def test_kiosk_setting_preserved_across_other_config_updates(client, sessions, admin):
    admin_token = admin["token"]
    _enable_kiosk(client, admin_token, True, cashier_totals=True)

    # Enviar display-settings sin kiosk_autologin_enabled conserva True
    res = client.put(
        "/api/admin/display-settings",
        json={"cashier_can_view_totals": False},
        headers=_bearer(admin_token),
    )
    assert res.status_code == 200
    assert res.json() == {"cashier_can_view_totals": False, "kiosk_autologin_enabled": True}

    with sessions() as db:
        uc = get_admin_use_cases(db)
        uc.update_server_config(UpdateConfigIn(tts_enabled=False), "ana", "127.0.0.1")
        uc.update_email_config(UpdateEmailConfigIn(email_enabled=False, email_username="test@example.com"), "ana", "127.0.0.1")
        cfg = SqlAlchemyConfigRepository(db).get_settings()
        assert cfg.kiosk_autologin_enabled is True
        assert cfg.cashier_can_view_totals is False


def test_existing_config_migrates_kiosk_autologin_to_false(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'vieja_kiosk.db').as_posix()}")
    try:
        monkeypatch.setattr(database, "engine", engine)
        database.init_database()
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE system_config DROP COLUMN kiosk_autologin_enabled")
            conn.exec_driver_sql(
                "INSERT INTO system_config (id, api_token, server_port, tts_enabled, tts_voice, github_repo,"
                " auto_update_enabled, cashier_can_view_totals, email_enabled, email_imap_host, email_imap_port,"
                " email_username, email_password, email_account_alias, email_poll_seconds, email_folder, email_last_uid,"
                " updated_at) VALUES (1, 'tok', 8000, 1, 'voz', 'a/b', 1, 1, 0, 'h', 993, '', '', 'Caja', 25, 'INBOX', 0,"
                " '2026-01-01 00:00:00.000000')"
            )
        database.init_database()
        with database.sessionmaker(bind=engine)() as db:
            cfg = SqlAlchemyConfigRepository(db).get_settings()
            assert cfg.kiosk_autologin_enabled is False
            assert cfg.api_token == "tok"
    finally:
        engine.dispose()


def test_socketio_active_connections_disconnected_on_revocation(client, admin):
    admin_token = admin["token"]
    code = _pos_code(client, admin_token)
    _enable_kiosk(client, admin_token, True)
    kiosk_token = client.post("/api/auth/kiosk-login", headers={"X-Pos-Code": code}).json()["token"]
    client.cookies.clear()

    # Crear usuario cajero y obtener token
    cajero = client.post(
        "/api/admin/users",
        json={"username": "caj_rev", "full_name": "Cajero Rev", "password": "clave-cajero"},
        headers=_bearer(admin_token),
    )
    assert cajero.status_code == 201
    caj_id = cajero.json()["id"]
    caj_token = client.post("/api/auth/login", json={"username": "caj_rev", "password": "clave-cajero"}).json()["token"]
    client.cookies.clear()

    # Levantar ASGI real en puerto libre
    sock = sockets.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    config = uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="error")
    server = main._BackgroundUvicornServer(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started

    async def exercise():
        kiosk_sio = socketio.AsyncClient(reconnection=False)
        agent_sio = socketio.AsyncClient(reconnection=False)
        user_sio = socketio.AsyncClient(reconnection=False)
        try:
            await kiosk_sio.connect(
                f"http://127.0.0.1:{port}",
                headers={"Cookie": f"nequipos_token={kiosk_token}"},
                transports=["websocket"],
            )
            await agent_sio.connect(
                f"http://127.0.0.1:{port}",
                auth={"pos_code": code, "agent": "win7_python_tray"},
                transports=["websocket"],
            )
            await user_sio.connect(
                f"http://127.0.0.1:{port}",
                auth={"token": caj_token, "agent": "web_browser"},
                transports=["websocket"],
            )
            await asyncio.sleep(0.1)
            assert socket_manager.get_active_client_count() == 3

            # 1) Desactivar autologin desconecta SOLO el socket kiosco
            _enable_kiosk(client, admin_token, False)
            await asyncio.sleep(0.2)
            assert not kiosk_sio.connected
            assert agent_sio.connected
            assert user_sio.connected

            # 2) Cambiar contraseña desconecta el socket del usuario cajero
            res = client.patch(
                f"/api/admin/users/{caj_id}/password",
                json={"new_password": "nueva-clave-cajero"},
                headers=_bearer(admin_token),
            )
            assert res.status_code == 200
            await asyncio.sleep(0.2)
            assert not user_sio.connected
            assert agent_sio.connected

            # 3) Rotar api_token desconecta el agente que usaba pos_code
            rot = client.post("/api/admin/config/rotate-token", headers=_bearer(admin_token))
            assert rot.status_code == 200
            await asyncio.sleep(0.2)
            assert not agent_sio.connected
            assert socket_manager.get_active_client_count() == 0
        finally:
            for c in (kiosk_sio, agent_sio, user_sio):
                if c.connected:
                    await c.disconnect()

    try:
        asyncio.run(exercise())
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        assert not is_socket_auth_still_valid({"auth_kind": "kiosk", "tk_fp": "wrong"})
