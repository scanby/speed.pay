from __future__ import annotations

import hmac
from http.cookies import CookieError, SimpleCookie
from typing import Any, Dict, Optional

from fastapi import HTTPException

from app.domain.entities import UserRole
from app.infrastructure.database import SessionLocal
from app.infrastructure.repositories_impl import SqlAlchemyConfigRepository, SqlAlchemyUserRepository
from app.infrastructure.security import api_token_fingerprint, decode_access_token, derive_pos_client_code
from app.presentation.dependencies import get_current_user


def authorize_pos_client_context(environ: dict, auth: dict) -> Optional[Dict[str, Any]]:
    """
    Los avisos llevan nombres y montos: solo entran quienes tienen sesión iniciada, el token
    del servidor o el código de caja, que solo sirve para escuchar.
    Devuelve contexto suficiente para revalidar y revocar sockets activos en caliente.
    """
    code = str(auth.get("pos_code") or "").strip()
    api_token = str(auth.get("api_token") or "").strip()
    session_token = str(auth.get("token") or "") or _session_cookie(environ)
    with SessionLocal() as db:
        if code or api_token:
            expected = SqlAlchemyConfigRepository(db).get_settings().api_token
            if code and is_pos_client_code(code, expected):
                return {
                    "identity": "código de caja",
                    "auth_kind": "pos_code",
                    "kiosk": False,
                    "user_id": None,
                    "tk_fp": api_token_fingerprint(expected),
                    "token_version": None,
                }
            if api_token and _same(api_token, expected):
                return {
                    "identity": "token del servidor",
                    "auth_kind": "api_token",
                    "kiosk": False,
                    "user_id": None,
                    "tk_fp": api_token_fingerprint(expected),
                    "token_version": None,
                }
        if not session_token:
            return None
        try:
            claims = decode_access_token(session_token)
            user = get_current_user(db, session_token, None)
        except Exception:
            return None
        if claims.get("kiosk") is True:
            return {
                "identity": user.username,
                "auth_kind": "kiosk",
                "kiosk": True,
                "user_id": 0,
                "tk_fp": str(claims.get("tk_fp") or ""),
                "token_version": None,
            }
        return {
            "identity": user.username,
            "auth_kind": "user",
            "kiosk": False,
            "user_id": user.id,
            "tk_fp": None,
            "token_version": user.token_version,
        }


def authorize_pos_client(environ: dict, auth: dict) -> Optional[str]:
    ctx = authorize_pos_client_context(environ, auth)
    return str(ctx["identity"]) if ctx else None


def is_socket_auth_still_valid(ctx: Dict[str, Any]) -> bool:
    auth_kind = ctx.get("auth_kind")
    if auth_kind not in ("pos_code", "api_token", "kiosk", "user"):
        return True
    with SessionLocal() as db:
        if auth_kind in ("pos_code", "api_token", "kiosk"):
            cfg = SqlAlchemyConfigRepository(db).get_settings()
            expected_fp = api_token_fingerprint(cfg.api_token)
            if not _same(str(ctx.get("tk_fp") or ""), expected_fp):
                return False
            if auth_kind == "kiosk" and not cfg.kiosk_autologin_enabled:
                return False
            return True
        user_id = ctx.get("user_id")
        if user_id is None:
            return False
        user = SqlAlchemyUserRepository(db).get_by_id(int(user_id))
        return bool(
            user
            and user.is_active
            and user.role in (UserRole.ADMIN, UserRole.CAJERO)
            and user.token_version == ctx.get("token_version")
        )


def is_pos_client_code(code: str, api_token: str) -> bool:
    return _same(code.strip().upper(), derive_pos_client_code(api_token))


def _same(given: str, expected: str) -> bool:
    return hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8"))


def _session_cookie(environ: dict) -> str:
    try:
        cookie = SimpleCookie(environ.get("HTTP_COOKIE", "")).get("nequipos_token")
    except CookieError:
        return ""
    return cookie.value if cookie else ""
