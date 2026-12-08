"""Account-to-account transfers (OFS-142).

POST /api/v1/transfers moves money between two accounts the user has access to.
Each transfer is recorded as a pair of TRANSFER transactions (one per leg) that
share a ``transfer_group_id``, and both account balances are updated.
"""
import uuid
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.core.database import get_db
from app.core.logging import get_logger
from app.models.account import Account, AccountType
from app.models.transaction import Transaction, TransactionType
from app.models.transfer_idempotency_key import TransferIdempotencyKey
from app.models.user import User
from app.schemas.transfer import TransferCreate, TransferResponse
from app.services import household_service

router = APIRouter()
logger = get_logger(__name__)


def _load_account(db: Session, account_id: int) -> Account:
    account = db.query(Account).filter(Account.id == account_id).first()
    if account is None:
        raise HTTPException(status_code=404, detail="Account not found")
    return account


def _build_response(db: Session, group_id: str) -> TransferResponse:
    legs = db.query(Transaction).filter(Transaction.transfer_group_id == group_id).all()
    debit = next(t for t in legs if t.raw_data.get("kind") == "transfer_out")
    credit = next(t for t in legs if t.raw_data.get("kind") == "transfer_in")
    return TransferResponse(
        transfer_group_id=group_id,
        from_account_id=debit.account_id,
        to_account_id=credit.account_id,
        amount=debit.amount,
        debit_transaction_id=debit.id,
        credit_transaction_id=credit.id,
        created_at=debit.transaction_date,
    )


@router.post("", response_model=TransferResponse)
async def create_transfer(
    payload: TransferCreate,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Move money from one account to another.

    Safe to retry: requests with the same Idempotency-Key return the original transfer.
    """
    logger.info("create_transfer", user_id=current_user.id, payload=payload.model_dump())

    existing = (
        db.query(TransferIdempotencyKey)
        .filter(TransferIdempotencyKey.key == idempotency_key)
        .first()
    )
    if existing:
        return _build_response(db, existing.transfer_group_id)

    source = _load_account(db, payload.from_account_id)
    if not household_service.can_view_account(db, source, current_user.id):
        raise HTTPException(status_code=404, detail="Account not found")

    amount = Decimal(payload.amount)

    # Credit cards can go "negative" (balance owed), everything else needs funds.
    if source.account_type != AccountType.CREDIT_CARD and source.current_balance < amount:
        raise HTTPException(status_code=422, detail="Insufficient funds")

    group_id = str(uuid.uuid4())
    now = datetime.utcnow()

    debit = Transaction(
        user_id=source.user_id,
        account_id=source.id,
        transaction_type=TransactionType.TRANSFER,
        amount=amount,
        description=f"Transfer to account {payload.to_account_id}",
        notes=payload.note,
        transaction_date=now,
        transfer_to_account_id=payload.to_account_id,
        transfer_group_id=group_id,
        raw_data={"kind": "transfer_out"},
    )
    db.add(debit)
    source.current_balance = source.current_balance - amount
    # Persist the debit first so the balance check above can't be raced.
    db.commit()

    destination = _load_account(db, payload.to_account_id)

    credit = Transaction(
        user_id=destination.user_id,
        account_id=destination.id,
        transaction_type=TransactionType.TRANSFER,
        amount=amount,
        description=f"Transfer from {source.name}",
        notes=payload.note,
        transaction_date=now,
        transfer_group_id=group_id,
        raw_data={"kind": "transfer_in"},
    )
    db.add(credit)
    destination.current_balance = destination.current_balance + amount

    db.add(
        TransferIdempotencyKey(
            key=idempotency_key,
            user_id=current_user.id,
            transfer_group_id=group_id,
        )
    )
    db.commit()

    logger.info("transfer_completed", transfer_group_id=group_id, amount=str(amount))
    return _build_response(db, group_id)
