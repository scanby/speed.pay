import csv
import hashlib
import io
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event

import app.infrastructure.database as database
from app.infrastructure.device_registry import DevicePresenceRegistry
from app.infrastructure.security import hash_password
from app.main import fastapi_app
from app.presentation.routes import deposit_routes


# DDL SQLite generado a partir de Base.metadata en 5d8137b.
LEGACY_SCHEMA = """
CREATE TABLE audit_logs (
    id INTEGER NOT NULL,
    actor_username VARCHAR(64) NOT NULL,
    action VARCHAR(80) NOT NULL,
    details TEXT NOT NULL,
    ip_address VARCHAR(45) NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE INDEX ix_audit_logs_actor_username ON audit_logs (actor_username);

CREATE INDEX ix_audit_logs_created_at ON audit_logs (created_at);

CREATE TABLE nequi_accounts (
    id INTEGER NOT NULL,
    alias VARCHAR(80) NOT NULL,
    phone_number VARCHAR(20) NOT NULL,
    device_label VARCHAR(100) NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_nequi_accounts_alias ON nequi_accounts (alias);

CREATE TABLE system_config (
    id INTEGER NOT NULL,
    api_token VARCHAR(128) NOT NULL,
    server_port INTEGER NOT NULL,
    tts_enabled BOOLEAN NOT NULL,
    tts_voice VARCHAR(64) NOT NULL,
    github_repo VARCHAR(160) NOT NULL,
    auto_update_enabled BOOLEAN NOT NULL,
    email_enabled BOOLEAN NOT NULL,
    email_imap_host VARCHAR(160) NOT NULL,
    email_imap_port INTEGER NOT NULL,
    email_username VARCHAR(160) NOT NULL,
    email_password VARCHAR(255) NOT NULL,
    email_account_alias VARCHAR(80) NOT NULL,
    email_poll_seconds INTEGER NOT NULL,
    email_folder VARCHAR(80) NOT NULL,
    email_last_uid INTEGER NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE TABLE users (
    id INTEGER NOT NULL,
    username VARCHAR(64) NOT NULL,
    full_name VARCHAR(128) NOT NULL,
    password_hash VARCHAR(255) NOT NULL,
    role VARCHAR(16) NOT NULL,
    is_active BOOLEAN NOT NULL,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id)
);

CREATE UNIQUE INDEX ix_users_username ON users (username);

CREATE TABLE deposit_transactions (
    id INTEGER NOT NULL,
    idempotency_hash VARCHAR(64) NOT NULL,
    account_id INTEGER NOT NULL,
    account_alias VARCHAR(80) NOT NULL,
    sender_name VARCHAR(160) NOT NULL,
    amount_cop NUMERIC(14, 2) NOT NULL,
    amount_words VARCHAR(255) NOT NULL,
    raw_notification TEXT NOT NULL,
    source VARCHAR(32) NOT NULL,
    confirmed_channels VARCHAR(120) NOT NULL,
    audio_filename VARCHAR(128),
    captured_at DATETIME NOT NULL,
    received_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(account_id) REFERENCES nequi_accounts (id) ON DELETE RESTRICT
);

CREATE INDEX ix_deposit_captured_account ON deposit_transactions (captured_at, account_id);

CREATE INDEX ix_deposit_transactions_captured_at ON deposit_transactions (captured_at);

CREATE UNIQUE INDEX ix_deposit_transactions_idempotency_hash ON deposit_transactions (idempotency_hash);
"""

PASSWORD = "clave-de-la-version-anterior"
TOKEN = "token-del-servidor-legado"
FORMULA = "=CMD|' /C calc'!A0"
HISTORICAL_TABLES = (
    "users", "nequi_accounts", "deposit_transactions", "system_config", "audit_logs",
)


def _table_snapshot(db, table):
    rows = db.execute(f"SELECT * FROM {table} ORDER BY id")
    return [col[0] for col in rows.description], rows.fetchall()


def _seed_legacy(db, has_channels):
    local_day = date.today()
    captured = datetime.combine(local_day, time(12)).astimezone(timezone.utc)
    timestamp = captured.replace(tzinfo=None).isoformat(" ", timespec="microseconds")

    db.executescript(LEGACY_SCHEMA)
    # 5d8137b ya declara la columna. Reproducimos también el esquema previo a ese ALTER.
    if not has_channels:
        db.execute("ALTER TABLE deposit_transactions DROP COLUMN confirmed_channels")
    password_hash = hash_password(PASSWORD)
    db.executemany("INSERT INTO users VALUES (?,?,?,?,?,?,?)", [
        (1, "admin-legado", "Administradora original", password_hash, "ADMIN", 1, timestamp),
        (2, "cajero-legado", "Cajero original", password_hash, "CAJERO", 1, timestamp),
    ])
    db.executemany("INSERT INTO nequi_accounts VALUES (?,?,?,?,?,?)", [
        (1, "+Caja principal", "3000000011", "Teléfono anterior", 1, timestamp),
        (2, "Caja alterna", "3000000022", "Respaldo anterior", 1, timestamp),
    ])
    db.execute("INSERT INTO audit_logs VALUES (?,?,?,?,?,?)",
               (1, "admin-legado", "SETUP", "Instalación anterior", "127.0.0.1", timestamp))
    db.execute("INSERT INTO system_config VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
        1, TOKEN, 8123, 0, "es-CO-GonzaloNeural", "local/repositorio", 0, 0, "imap.example.test",
        993, "notificaciones@example.test", "test-imap-password", "+Caja principal", 42, "Pagos",
        87, timestamp,
    ))

    rows = [
        (11, 1, "+Caja principal", FORMULA, "10000.25", "mil", "Pago Ref: M1234567",
         "ANDROID_NOTIFICATION", "historial.mp3"),
        (12, 2, "Caja alterna", "Elsa Ruiz", "20000.60", "veinte mil", "Pago confirmado",
         "ANDROID_SMS", None),
        (13, 1, "+Caja principal", "Sistema POS", "900000.00", "novecientos mil", "Prueba antigua",
         "MANUAL_TEST", None),
    ]
    for tx_id, account_id, alias, sender, amount, words, raw, source, audio in rows:
        # Fórmula histórica de 5d8137b para los remitentes usados en esta fixture.
        normalized = "cmd c calc a0" if sender == FORMULA else sender.lower()
        old_key = f"{account_id}|{normalized}|{amount}|{int(captured.timestamp()) // 120}"
        old_hash = hashlib.sha256(old_key.encode()).hexdigest()
        fields = (
            "id", "idempotency_hash", "account_id", "account_alias", "sender_name", "amount_cop",
            "amount_words", "raw_notification", "source", "audio_filename", "captured_at", "received_at",
        )
        values = (tx_id, old_hash, account_id, alias, sender, amount, words, raw, source, audio,
                  timestamp, timestamp)
        if has_channels:
            fields += ("confirmed_channels",)
            values += ("ANDROID_NOTIFICATION,EMAIL_IMAP" if tx_id == 11 else source,)
        placeholders = ",".join("?" for _ in fields)
        db.execute(f"INSERT INTO deposit_transactions ({','.join(fields)}) VALUES ({placeholders})", values)
    db.commit()
    return captured


@pytest.fixture(params=[True, False], ids=["5d8137b", "sin-confirmed-channels"])
def migrated(request, tmp_path, monkeypatch):
    path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(path)) as old:
        captured = _seed_legacy(old, request.param)
        snapshots = {table: _table_snapshot(old, table) for table in HISTORICAL_TABLES}
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    event.listen(engine, "connect", database._set_sqlite_wal_pragmas)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", database.sessionmaker(bind=engine, autoflush=False))
    monkeypatch.setattr(deposit_routes, "device_registry", DevicePresenceRegistry())
    try:
        database.init_database()
        database.init_database()
        # TestClient sin lifespan: no arrancar correo, actualizaciones ni precarga de voz.
        client = TestClient(fastapi_app)
        try:
            yield client, path, captured, snapshots
        finally:
            client.close()
    finally:
        engine.dispose()


def _login(client, username, password=PASSWORD):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def test_migration_is_idempotent_and_preserves_every_legacy_column(migrated):
    _, path, _, snapshots = migrated
    with closing(sqlite3.connect(path)) as db:
        for table, (columns, expected) in snapshots.items():
            assert db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY id").fetchall() == expected
        assert db.execute("SELECT token_version FROM users ORDER BY id").fetchall() == [(1,), (1,)]
        assert db.execute("SELECT cashier_can_view_totals FROM system_config").fetchone() == (1,)
        first_channels = "ANDROID_NOTIFICATION"
        if "confirmed_channels" in snapshots["deposit_transactions"][0]:
            first_channels += ",EMAIL_IMAP"
        assert db.execute("SELECT confirmed_channels FROM deposit_transactions ORDER BY id").fetchall() == [
            (first_channels,), ("ANDROID_SMS",), ("MANUAL_TEST",),
        ]
        assert db.execute(
            "SELECT transaction_id, reference_code FROM deposit_notices ORDER BY transaction_id"
        ).fetchall() == [(11, "M1234567"), (12, None), (13, None)]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_legacy_login_password_reset_and_last_admin_protection(migrated):
    client, path, _, _ = migrated
    cashier = _login(client, "cajero-legado")
    assert cashier.status_code == 200, cashier.text
    cashier_token = cashier.json()["token"]
    assert client.get("/api/auth/me").json()["role"] == "CAJERO"

    admin = _login(client, "admin-legado")
    assert admin.status_code == 200, admin.text
    assert admin.json()["user"]["role"] == "ADMIN"
    block = client.patch("/api/admin/users/1/status", params={"is_active": "false"})
    assert block.status_code == 409, block.text
    assert client.get("/api/auth/me").status_code == 200

    changed = client.patch("/api/admin/users/2/password", json={"new_password": "clave-renovada"})
    assert changed.status_code == 200, changed.text
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT token_version FROM users ORDER BY id").fetchall() == [(1,), (2,)]
    client.cookies.clear()
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {cashier_token}"}).status_code == 401
    assert _login(client, "cajero-legado").status_code == 401
    assert _login(client, "cajero-legado", "clave-renovada").status_code == 200


def test_legacy_retry_heartbeat_today_and_csv(migrated):
    client, path, captured, _ = migrated
    headers = {"X-Api-Token": TOKEN}
    replay = client.post("/api/deposits/ingest", headers=headers, json={
        "account_alias": "+Caja principal", "sender_name": FORMULA, "amount_cop": "10000.25",
        "source": "ANDROID_NOTIFICATION", "raw_notification": "Pago Ref: M1234567",
        "captured_at": captured.isoformat(),
    })
    assert replay.status_code == 409, replay.text
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT id FROM deposit_transactions ORDER BY id").fetchall() == [(11,), (12,), (13,)]
        assert db.execute("SELECT COUNT(*) FROM deposit_notices").fetchone() == (3,)

    heartbeat = client.post("/api/devices/heartbeat", headers=headers, json={
        "device_id": "tel-legado", "device_model": "Teléfono anterior", "app_version": "0.1.16",
        "account_alias": "+Caja principal", "listener_enabled": True, "listener_connected": True,
        "battery_unrestricted": True, "pending_queue_count": 0,
    })
    assert heartbeat.status_code == 200, heartbeat.text
    assert heartbeat.json()["device_status"] == "listening"

    assert _login(client, "admin-legado").status_code == 200
    day = client.get("/api/deposits/today")
    assert day.status_code == 200, day.text
    data = day.json()
    assert data["count"] == data["metrics"]["deposit_count"] == 2
    assert Decimal(data["total_cop"]) == Decimal(data["metrics"]["sales_total_cop"]) == Decimal("30000.85")
    assert {item["id"] for item in data["items"]} == {11, 12}

    local_day = captured.astimezone().date().isoformat()
    export = client.get("/api/deposits/export", params={"start_date": local_day, "end_date": local_day})
    assert export.status_code == 200, export.text
    assert export.headers["content-type"].startswith("text/csv")
    records = list(csv.DictReader(io.StringIO(export.text)))
    assert len(records) == 2
    assert any(row["Remitente"] == "'" + FORMULA for row in records)
    assert any("'+Caja principal" in row.values() for row in records)
