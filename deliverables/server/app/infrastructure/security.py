from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

import bcrypt
import jwt

from app.domain.entities import UserRole
from app.domain.exceptions import UnauthorizedError
from app.infrastructure.config import settings


def hash_password(plain_password: str) -> str:
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(plain_password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            password_hash.encode("utf-8"),
        )
    except ValueError:
        return False


def create_access_token(
    user_id: int,
    username: str,
    role: UserRole,
    token_version: int = 1,
    expires_minutes: Optional[int] = None,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    now = datetime.utcnow()
    ttl = settings.JWT_EXPIRE_MINUTES if expires_minutes is None else expires_minutes
    payload: Dict[str, Any] = dict(extra_claims) if extra_claims else {}
    payload.update({
        "sub": str(user_id),
        "username": username,
        "role": role.value,
        "ver": token_version,
        "iat": now,
        "exp": now + timedelta(minutes=ttl),
    })
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def api_token_fingerprint(api_token: str) -> str:
    """Huella corta del token de servidor para revocar sesiones kiosco al rotarlo."""
    return hashlib.sha256(api_token.encode("utf-8")).hexdigest()[:16]


def decode_access_token(token: str) -> Dict[str, Any]:
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
        )
    except jwt.PyJWTError as exc:
        raise UnauthorizedError("Sesión expirada o token JWT inválido.") from exc


def derive_pos_client_code(api_token: str) -> str:
    """
    Código con el que el programa de caja de Windows recibe avisos. Se deriva del token para
    que cambie al rotarlo, pero no permite deducirlo ni registrar pagos.
    """
    digest = hmac.new(api_token.encode("utf-8"), b"pos-client", hashlib.sha256).digest()
    code = base64.b32encode(digest[:10]).decode("ascii")
    return "-".join(code[i:i + 4] for i in range(0, 16, 4))


def _audio_signature(filename: str) -> str:
    key = settings.JWT_SECRET_KEY.encode("utf-8")
    return hmac.new(key, b"audio:" + filename.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def signed_audio_url(filename: str) -> str:
    """La firma va en la ruta: cada caja descarga su aviso sin credenciales y se conserva la extensión."""
    return f"/static/audio/{_audio_signature(filename)}/{filename}"


def is_valid_audio_signature(signature: str, filename: str) -> bool:
    return hmac.compare_digest(signature.encode("utf-8"), _audio_signature(filename).encode("utf-8"))


def generate_device_api_token() -> str:
    return f"nqp_{secrets.token_urlsafe(32)}"
