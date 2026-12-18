"""Transaction notes: edit via PATCH, preserved and combined on merge."""
import asyncio
import os
from datetime import date

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ["FT_DATABASE_URL"] = "sqlite://"

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
import app.models  # noqa: F401
import app.models.household_invitation  # noqa: F401
from app.api.transactions import (
    MergeTransactionsRequest,
    TransactionUpdate,
    merge_transactions,
    update_transaction,
)
from app.models.account import Account, AccountType
from app.models.transaction import Transaction, TransactionType
from app.models.user import User


@pytest.fixture()
def setup():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    user = User(email="a@x.com", username="a", hashed_password="x")
    db.add(user); db.flush()
    acct = Account(user_id=user.id, name="Card", account_type=AccountType.CREDIT_CARD)
    db.add(acct); db.flush()
    order = Transaction(user_id=user.id, account_id=acct.id, amount=50, description="AMZN",
                        transaction_type=TransactionType.EXPENSE, transaction_date=date(2026, 12, 1))
    ret = Transaction(user_id=user.id, account_id=acct.id, amount=50, description="AMZN RETURN",
                      transaction_type=TransactionType.REFUND, transaction_date=date(2026, 12, 10))
    db.add_all([order, ret]); db.commit()
    yield db, user, order, ret
    db.close()


def _patch(db, user, txn, **fields):
    return asyncio.run(update_transaction(txn.id, TransactionUpdate(**fields), user, db))


def test_set_edit_and_clear_note(setup):
    db, user, order, _ = setup
    assert _patch(db, user, order, notes="  Amazon order  ")["notes"] == "Amazon order"
    assert _patch(db, user, order, category_id=None)["notes"] == "Amazon order"  # untouched when omitted
    assert _patch(db, user, order, notes="   ")["notes"] is None


def test_merge_keeps_and_combines_notes(setup):
    db, user, order, ret = setup
    _patch(db, user, order, notes="Amazon order")
    _patch(db, user, ret, notes="Returned: wrong size")
    result = asyncio.run(merge_transactions(
        MergeTransactionsRequest(transaction_ids=[order.id, ret.id], primary_id=order.id), user, db))
    assert result["notes"] == "Amazon order\nReturned: wrong size"
    assert result["amount"] == 0.0
