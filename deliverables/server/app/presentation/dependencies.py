from __future__ import annotations

import hmac
from typing import Optional

from fastapi import Cookie, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.application.use_cases import AdminUseCases, AuthUseCases, DepositUseCases
from app.domain.entities import ServerSettings, User, UserRole
from app.domain.exceptions import UnauthorizedError
from app.infrastructure.database import get_db_session
from app.infrastructure.repositories_impl import (
    SqlAlchemyAccountRepository,
    SqlAlchemyAuditRepository,
    SqlAlchemyConfigRepository,
    SqlAlchemyTransactionRepository,
    SqlAlchemyUserRepository,
)
from app.infrastructure.security import api_token_fingerprint, decode_access_token
from app.infrastructure.socketio_manager import socket_manager
from app.infrastructure.tts_service import HybridSpanishTtsService

_tts_singleton = HybridSpanishTtsService()


def get_auth_use_cases(db: Session = Depends(get_db_session)) -> AuthUseCases:
    return AuthUseCases(
        user_repo=SqlAlchemyUserRepository(db),
        audit_repo=SqlAlchemyAuditRepository(db),
        config_repo=SqlAlchemyConfigRepository(db),
    )


def get_deposit_use_cases(db: Session = Depends(get_db_session)) -> DepositUseCases:
    return DepositUseCases(
        tx_repo=SqlAlchemyTransactionRepository(db),
        account_repo=SqlAlchemyAccountRepository(db),
        config_repo=SqlAlchemyConfigRepository(db),
        tts_service=_tts_singleton,
        ws_manager=socket_manager,
        audit_repo=SqlAlchemyAuditRepository(db),
    )


def get_admin_use_cases(db: Session = Depends(get_db_session)) -> AdminUseCases:
    return AdminUseCases(
        user_repo=SqlAlchemyUserRepository(db),
        account_repo=SqlAlchemyAccountRepository(db),
        config_repo=SqlAlchemyConfigRepository(db),
        audit_repo=SqlAlchemyAuditRepository(db),
        tts_service=_tts_singleton,
        ws_manager=socket_manager,
    )


def get_current_user(
    db: Session = Depends(get_db_session),
    nequipos_token: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = Header(default=None),
) -> User:
    raw_token: Optional[str] = nequipos_token
    if not raw_token and authorization and authorization.startswith("Bearer "):
        raw_token = authorization.replace("Bearer ", "", 1).strip()

    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticación requerida.",
        )

    try:
        claims = decode_access_token(raw_token)
        if claims.get("kiosk") is True:
            if claims.get("role") != UserRole.CAJERO.value:
                raise UnauthorizedError("Sesión kiosco inválida.")
            cfg = SqlAlchemyConfigRepository(db).get_settings()
            expected_fp = api_token_fingerprint(cfg.api_token)
            given_fp = str(claims.get("tk_fp") or "")
            if not cfg.kiosk_autologin_enabled or not hmac.compare_digest(given_fp, expected_fp):
                raise UnauthorizedError("Sesión kiosco revocada. Inicia sesión de nuevo.")
            return User(
                id=0,
                username="caja_kiosco",
                full_name=str(claims.get("full_name") or "Caja POS"),
                password_hash="",
                role=UserRole.CAJERO,
                is_active=True,
            )
        user_id = int(claims["sub"])
    except (UnauthorizedError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))

    user = SqlAlchemyUserRepository(db).get_by_id(user_id)
    if not user or not user.is_active or claims.get("ver") != user.token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión no vigente. Inicia sesión de nuevo.",
        )
    return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere rol Administrador para esta operación.",
        )
    return current_user


def get_server_settings(db: Session = Depends(get_db_session)) -> ServerSettings:
    return SqlAlchemyConfigRepository(db).get_settings()


def require_device_token(
    db: Session = Depends(get_db_session),
    x_api_token: Optional[str] = Header(default=None),
) -> None:
    cfg = SqlAlchemyConfigRepository(db).get_settings()
    if not x_api_token or not hmac.compare_digest(x_api_token.strip().encode(), cfg.api_token.encode()):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de dispositivo Android inválido o ausente.",
        )
