from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.infrastructure.database import SessionLocal, init_database
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository
from app.main import fastapi_app
from app.presentation import dependencies

T0 = datetime(2026, 12, 26, 15, 0, 5, 120000, tzinfo=timezone.utc)
PUSH, SMS, EMAIL = "ANDROID_NOTIFICATION", "ANDROID_SMS", "EMAIL_IMAP"


@pytest.fixture
def ingest(monkeypatch):
    class NoVoice:
        async def synthesize_deposit_phrase(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(dependencies, "_tts_singleton", NoVoice())
    init_database()
    with SessionLocal() as db:
        token = SqlAlchemyConfigRepository(db).get_settings().api_token
    client = TestClient(fastapi_app)
    alias = f"Caja {uuid4().hex[:8]}"

    def _send(sender, raw, seconds=0.0, source=PUSH, amount="18000"):
        return client.post(
            "/api/deposits/ingest",
            headers={"X-Api-Token": token},
            json={
                "account_alias": alias, "sender_name": sender, "amount_cop": amount,
                "raw_notification": raw, "source": source,
                "captured_at": (T0 + timedelta(seconds=seconds)).isoformat(),
            },
        ).status_code

    return _send


def test_two_anonymous_customers_with_same_amount_are_both_saved(ingest) -> None:
    raw = "Recibiste un pago con QR de $18.000"
    assert ingest("Cliente Nequi", raw) == 201
    assert ingest("Cliente Nequi", raw, 40) == 201


def test_same_person_paying_twice_is_saved_twice(ingest) -> None:
    assert ingest("Ana Ruiz", "Recibiste $18.000 de Ana Ruiz Ref: M1000001") == 201
    assert ingest("Ana Ruiz", "Recibiste $18.000 de Ana Ruiz Ref: M2000002", 30) == 201


def test_network_retry_is_still_a_duplicate(ingest) -> None:
    assert ingest("Ana Ruiz", "Recibiste $18.000 de Ana Ruiz") == 201
    assert ingest("Ana Ruiz", "Recibiste $18.000 de Ana Ruiz") == 409


def test_one_payment_through_three_channels_counts_once(ingest) -> None:
    assert ingest("Luis Paz", "Luis Paz te envió $18.000") == 201
    assert ingest("Cliente QR/SMS", "Nequi: pago QR $18.000", 10, SMS) == 409
    assert ingest("Cliente QR/Email", "Nequi pago QR $18.000", 20, EMAIL) == 409


def test_two_payments_with_two_channels_each_count_twice(ingest) -> None:
    assert ingest("Luis Paz", "Luis Paz te envió $18.000") == 201
    assert ingest("Eva Gil", "Eva Gil te envió $18.000", 5) == 201
    assert ingest("Luis Paz", "Recibiste $18.000 de Luis Paz", 8, SMS) == 409
    assert ingest("Eva Gil", "Recibiste $18.000 de Eva Gil", 9, SMS) == 409
    assert ingest("Cliente QR/SMS", "Nequi: pago QR $18.000", 12, SMS) == 201


def test_billion_amount_does_not_crash(ingest) -> None:
    assert ingest("Ana Ruiz", "x", amount="1000000000") == 201


def test_session_signed_with_the_published_key_is_rejected() -> None:
    import jwt

    forged = jwt.encode({"sub": "1"}, "nequipos-dev-secret-change-in-production-64-bytes-minimum", "HS256")
    res = TestClient(fastapi_app).get("/api/admin/config", headers={"Authorization": f"Bearer {forged}"})
    assert res.status_code == 401
    assert "JWT" in res.json()["detail"]
