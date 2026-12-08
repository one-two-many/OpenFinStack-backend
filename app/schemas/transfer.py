from datetime import datetime
from decimal import Decimal
from typing import Optional

from pydantic import BaseModel, Field


class TransferCreate(BaseModel):
    """Request body for POST /transfers."""
    from_account_id: int
    to_account_id: int
    amount: float = Field(..., description="Amount to move, e.g. 125.50")
    note: Optional[str] = Field(default=None, max_length=500)


class TransferResponse(BaseModel):
    """Response for POST /transfers (also returned on idempotent replay)."""
    transfer_group_id: str
    from_account_id: int
    to_account_id: int
    amount: Decimal
    debit_transaction_id: int
    credit_transaction_id: int
    created_at: datetime
