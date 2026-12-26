from app.infrastructure.config import resolve_jwt_secret

PUBLISHED = "nequipos-dev-secret-change-in-production-64-bytes-minimum"
PLACEHOLDER = "CHANGE_THIS_TO_A_64_CHAR_RANDOM_HEX_SECRET"


def test_public_or_weak_secrets_are_replaced_and_persisted(tmp_path) -> None:
    for i, configured in enumerate(("", PUBLISHED, PLACEHOLDER, "corta")):
        path = tmp_path / str(i) / "jwt_secret.key"
        first = resolve_jwt_secret(configured, path)
        assert first != configured and len(first) == 64
        assert resolve_jwt_secret(configured, path) == first


def test_each_installation_gets_its_own_secret(tmp_path) -> None:
    assert resolve_jwt_secret("", tmp_path / "a.key") != resolve_jwt_secret("", tmp_path / "b.key")


def test_private_configured_secret_is_respected(tmp_path) -> None:
    path = tmp_path / "jwt_secret.key"
    assert resolve_jwt_secret("k" * 40, path) == "k" * 40
    assert not path.exists()
