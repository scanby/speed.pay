import asyncio
import socket as sockets
from pathlib import Path

import socketio
import uvicorn

import app.main as main
from app.infrastructure.config import settings
from app.infrastructure.security import derive_pos_client_code, signed_audio_url


def bearer(session):
    return {"Authorization": f"Bearer {session['token']}"}


def test_only_authorized_screens_receive_payments(admin, api_token):
    code = derive_pos_client_code(api_token)
    attempts = {
        "nada": ({}, {}), "código falso": ({"pos_code": "AAAA-AAAA-AAAA-AAAA"}, {}), "sesión falsa": ({"token": "x"}, {}),
        "código": ({"pos_code": code.lower()}, {}), "token": ({"api_token": api_token}, {}),
        "jwt": ({"token": admin["token"]}, {}), "cookie": ({}, {"Cookie": f"nequipos_token={admin['token']}"}),
    }

    async def run():
        with sockets.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        # Sin lifespan: no arranca el correo ni las actualizaciones
        server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, lifespan="off", log_level="error"))
        serving = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.02)
        clients, received = {}, []
        for name, (auth, headers) in attempts.items():
            sio = clients[name] = socketio.AsyncClient(reconnection=False)
            sio.on("new_deposit", lambda _payload, who=name: received.append(who))
            try:
                await sio.connect(f"http://127.0.0.1:{port}", auth=auth, headers=headers, transports=["websocket"])
            except socketio.exceptions.ConnectionError:
                pass
        await main.socket_manager.broadcast_deposit({"id": 1})
        await asyncio.sleep(0.3)
        for sio in clients.values():
            await sio.disconnect()
        server.should_exit = True
        await serving
        return sorted(received)

    assert asyncio.run(run()) == sorted(["código", "token", "jwt", "cookie"])


def test_listening_code_cannot_register_payments(client, api_token):
    res = client.post("/api/deposits/ingest", headers={"X-Api-Token": derive_pos_client_code(api_token)}, json={})
    assert res.status_code == 401


def test_audio_needs_a_signature_or_a_credential(client, admin, api_token):
    folder = Path(settings.AUDIO_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "a.mp3").write_bytes(b"voz")
    (folder / "secreto.txt").write_text("x")
    assert client.get(signed_audio_url("a.mp3")).content == b"voz"
    assert client.get("/static/audio/a.mp3").status_code == 401
    assert client.get(signed_audio_url("a.mp3").replace("a.mp3", "b.mp3")).status_code == 403
    for headers in (bearer(admin), {"X-Api-Token": api_token}):
        assert client.get("/static/audio/a.mp3", headers=headers).status_code == 200
        for name in ("secreto.txt", "..%2ftest.db", "%2e%2e%2ftest.db"):
            assert client.get(f"/static/audio/{name}", headers=headers).status_code in (403, 404)


def test_new_password_closes_old_sessions(client, admin):
    user = admin["user"]["id"]
    assert client.get("/api/auth/me", headers=bearer(admin)).status_code == 200
    client.patch(f"/api/admin/users/{user}/password", headers=bearer(admin), json={"new_password": "otra-clave"})
    assert client.get("/api/auth/me", headers=bearer(admin)).status_code == 401
    again = client.post("/api/auth/login", json={"username": "ana", "password": "otra-clave"}).json()
    client.cookies.clear()
    assert client.get("/api/auth/me", headers=bearer(again)).status_code == 200


def test_last_active_admin_cannot_be_disabled(client, admin):
    headers = bearer(admin)
    disable = f"/api/admin/users/{admin['user']['id']}/status?is_active=false"
    assert client.patch(disable, headers=headers).status_code == 409
    client.post("/api/admin/users", headers=headers, json={
        "username": "eva", "full_name": "Eva Gil", "password": "clave-larga", "role": "ADMIN",
    })
    assert client.patch(disable, headers=headers).status_code == 200
