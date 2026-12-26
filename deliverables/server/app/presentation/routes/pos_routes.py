from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.domain.entities import ServerSettings
from app.infrastructure.database import get_db_session
from app.infrastructure.updater_service import get_installed_version
from app.presentation.dependencies import get_current_user, get_server_settings
from app.presentation.socket_auth import is_pos_client_code

router = APIRouter(prefix="/api/pos", tags=["Cajas"])


@router.get("/verify")
def verify_pos_credential(
    db: Session = Depends(get_db_session),
    cfg: ServerSettings = Depends(get_server_settings),
    x_pos_code: Optional[str] = Header(default=None),
    pos_code: Optional[str] = Query(default=None),
    nequipos_token: Optional[str] = Cookie(default=None),
) -> dict:
    code = x_pos_code if x_pos_code is not None else pos_code
    if code is None:
        get_current_user(db, nequipos_token, None)
    elif not is_pos_client_code(code, cfg.api_token):
        # Si se envía un código, se juzga ese código aunque además haya una sesión válida
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Código de caja incorrecto.")
    return {"ok": True, "app_version": get_installed_version()}
