from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.infrastructure.config import settings
from app.infrastructure.database import get_db_session
from app.infrastructure.security import is_valid_audio_signature
from app.presentation.dependencies import get_current_user, require_device_token

router = APIRouter(prefix="/static/audio", tags=["Audio"])

_AUDIO_NAME = re.compile(r"[A-Za-z0-9_-]+\.(mp3|wav)")


def _audio_response(filename: str) -> FileResponse:
    # El patrón no admite separadores ni "..": el archivo siempre queda dentro de AUDIO_DIR
    path = Path(settings.AUDIO_DIR) / filename
    if not _AUDIO_NAME.fullmatch(filename) or not path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio no encontrado.")
    return FileResponse(path, media_type="audio/wav" if path.suffix == ".wav" else "audio/mpeg")


@router.get("/{signature}/{filename}")
def get_signed_audio(signature: str, filename: str) -> FileResponse:
    if not is_valid_audio_signature(signature, filename):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Firma de audio inválida.")
    return _audio_response(filename)


@router.get("/{filename}")
def get_audio(
    filename: str,
    db: Session = Depends(get_db_session),
    nequipos_token: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = Header(default=None),
    x_api_token: Optional[str] = Header(default=None),
    token: Optional[str] = Query(default=None),
) -> FileResponse:
    if x_api_token:
        require_device_token(db, x_api_token)
    else:
        get_current_user(db, nequipos_token or token, authorization)
    return _audio_response(filename)
