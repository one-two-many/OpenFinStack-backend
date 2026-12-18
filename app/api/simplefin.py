"""SimpleFIN Bridge integration endpoints (all under /api/v1/simplefin)."""
from datetime import date
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.models.user import User
from app.services.simplefin_client import SimpleFINError
from app.services.simplefin_sync import MAX_SYNC_DAYS, SimpleFINSyncService

router = APIRouter()


class ConnectRequest(BaseModel):
    setup_token: str = Field(..., min_length=1, max_length=2000)


class MapAccountRequest(BaseModel):
    account_id: Optional[int] = None  # null = unlink


class _DateRangeMixin(BaseModel):
    """Optional explicit window; when either date is set it overrides `days`."""
    days: Optional[int] = Field(None, ge=1, le=MAX_SYNC_DAYS)
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    # Local account ids to sync; null = every linked account.
    account_ids: Optional[List[int]] = None
    # Ignore each account's already-synced range and fetch the whole requested window.
    ignore_synced: bool = False

    @model_validator(mode="after")
    def _check_range(self):
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date must be on or before end_date")
        return self


class SyncPreviewRequest(_DateRangeMixin):
    refresh: bool = False  # bypass the short-lived fetch cache and re-query SimpleFIN


class SyncConfirmRequest(_DateRangeMixin):
    category_mappings: Dict[str, Optional[int]] = {}  # simplefin_id -> category_id
    type_overrides: Dict[str, str] = {}               # simplefin_id -> transaction type
    excluded_ids: List[str] = []
    skip_duplicates: bool = True


def _service(db: Session, user: User) -> SimpleFINSyncService:
    return SimpleFINSyncService(db, user)


def _bad_gateway(e: SimpleFINError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(e))


@router.get("/status")
def get_status(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    conn = _service(db, current_user).get_connection()
    return {
        "connected": conn is not None,
        "last_synced_at": conn.last_synced_at.isoformat() if conn and conn.last_synced_at else None,
        "last_error": conn.last_error if conn else None,
    }


@router.post("/connect")
def connect(
    request: ConnectRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Claim a one-time SimpleFIN setup token and store the resulting access URL (encrypted)."""
    try:
        _service(db, current_user).connect(request.setup_token)
    except SimpleFINError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {"connected": True}


@router.delete("/connection", status_code=status.HTTP_204_NO_CONTENT)
def disconnect(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _service(db, current_user).disconnect()


@router.get("/accounts")
def list_accounts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return _service(db, current_user).list_accounts()
    except SimpleFINError as e:
        raise _bad_gateway(e)


@router.put("/accounts/{simplefin_account_id}/map")
def map_account(
    simplefin_account_id: str,
    request: MapAccountRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        _service(db, current_user).map_account(simplefin_account_id, request.account_id)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except SimpleFINError as e:
        raise _bad_gateway(e)
    return {"ok": True}


@router.get("/linked-accounts")
def linked_accounts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Accounts linked to SimpleFIN with their synced range. Local only: no SimpleFIN request."""
    return {"accounts": _service(db, current_user).linked_accounts()}


@router.post("/sync/preview")
def sync_preview(
    request: SyncPreviewRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return _service(db, current_user).preview(request.days, request.start_date, request.end_date, request.refresh,
            request.account_ids, request.ignore_synced,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except SimpleFINError as e:
        raise _bad_gateway(e)


@router.post("/sync/confirm")
def sync_confirm(
    request: SyncConfirmRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        return _service(db, current_user).confirm(
            days=request.days,
            category_mappings=request.category_mappings,
            type_overrides=request.type_overrides,
            excluded_ids=request.excluded_ids,
            skip_duplicates=request.skip_duplicates,
            start_date=request.start_date,
            end_date=request.end_date,
            account_ids=request.account_ids,
            ignore_synced=request.ignore_synced,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except SimpleFINError as e:
        raise _bad_gateway(e)
