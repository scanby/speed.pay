from __future__ import annotations

from dataclasses import fields
from datetime import date, datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app.application.dtos import (
    DailyDepositsOut,
    DepositIngestIn,
    DepositOut,
    DeviceHeartbeatIn,
)
from app.application.use_cases import DepositUseCases
from app.domain.entities import ServerSettings, User
from app.domain.exceptions import DuplicateTransactionError, ForbiddenError
from app.infrastructure.device_registry import NequiTelemetry, device_registry
from app.infrastructure.updater_service import get_installed_version
from app.presentation.dependencies import (
    get_current_user,
    get_deposit_use_cases,
    get_server_settings,
    require_admin,
    require_device_token,
)

router = APIRouter(prefix="/api/deposits", tags=["Depósitos Nequi"])
devices_router = APIRouter(prefix="/api/devices", tags=["Dispositivos Android"])


@router.post(
    "/ingest",
    response_model=DepositOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_device_token)],
)
async def ingest_deposit(
    payload: DepositIngestIn,
    request: Request,
    use_cases: DepositUseCases = Depends(get_deposit_use_cases),
) -> DepositOut:
    client_ip = request.client.host if request.client else "unknown"
    try:
        return await use_cases.ingest_deposit(payload, client_ip)
    except DuplicateTransactionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ForbiddenError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/today", response_model=DailyDepositsOut)
def get_today_deposits(
    current_user: User = Depends(get_current_user),
    use_cases: DepositUseCases = Depends(get_deposit_use_cases),
) -> DailyDepositsOut:
    return use_cases.get_today_for_role(current_user.role)


@router.get("/history", response_model=List[DepositOut])
def get_history_deposits(
    start_date: date = Query(...),
    end_date: date = Query(...),
    account_id: Optional[int] = Query(default=None),
    _admin: User = Depends(require_admin),
    use_cases: DepositUseCases = Depends(get_deposit_use_cases),
) -> List[DepositOut]:
    return use_cases.get_history(start_date, end_date, account_id)


@router.get("/export")
def export_deposits_csv(
    start_date: date = Query(...),
    end_date: date = Query(...),
    account_id: Optional[int] = Query(default=None),
    _admin: User = Depends(require_admin),
    use_cases: DepositUseCases = Depends(get_deposit_use_cases),
) -> Response:
    csv_content = use_cases.export_csv(start_date, end_date, account_id)
    filename = f"nequipos_reporte_{start_date}_{end_date}.csv"
    return Response(
        content=csv_content.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@devices_router.post(
    "/heartbeat",
    dependencies=[Depends(require_device_token)],
)
def device_heartbeat(payload: DeviceHeartbeatIn, request: Request) -> dict:
    client_ip = request.client.host if request.client else "unknown"
    entry = device_registry.record_heartbeat(
        device_id=payload.device_id,
        device_model=payload.device_model,
        account_alias=payload.account_alias,
        ip_address=client_ip,
        app_version=payload.app_version,
        listener_enabled=payload.listener_enabled,
        listener_connected=payload.listener_connected,
        battery_unrestricted=payload.battery_unrestricted,
        pending_queue_count=payload.pending_queue_count,
        last_event_text=payload.last_event_text,
        sms_capture_enabled=payload.sms_capture_enabled,
        sms_permission_granted=payload.sms_permission_granted,
        telemetry=NequiTelemetry(**{f.name: getattr(payload, f.name) for f in fields(NequiTelemetry)}),
    )
    return {
        "status": "ok",
        "device_status": entry.status_code(),
        "server_version": get_installed_version(),
        "server_time_utc": datetime.utcnow().isoformat() + "Z",
    }


@devices_router.get("/verify", dependencies=[Depends(require_device_token)])
def verify_device_token(cfg: ServerSettings = Depends(get_server_settings)) -> dict:
    """Comprueba el token del teléfono. /api/health es público y no sirve para eso."""
    return {"ok": True, "app_version": get_installed_version(), "github_repo": cfg.github_repo}
