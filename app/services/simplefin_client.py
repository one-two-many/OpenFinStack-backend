"""
SimpleFIN Bridge HTTP client and transaction normalization.

Protocol notes (https://www.simplefin.org/protocol.html):
- A Setup Token is a Base64-encoded claim URL. POSTing to it (once) returns an Access URL
  whose userinfo carries HTTP Basic credentials.
- GET {access_url}/accounts supports start-date / end-date (epoch seconds, end exclusive),
  pending=1, account=<id> (repeatable) and balances-only=1.
- Amounts are numeric strings. Negative = money out of the account, positive = money in.
- v1 responses use `errors` (list of strings) and a per-account `org`; the v2 draft uses
  `errlist` (objects) and a top-level `connections` list joined on `conn_id`. Both are handled.
"""
import base64
import binascii
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit, unquote

import httpx

from app.core.logging import get_logger
from app.services.csv_import.base_parser import ParsedTransaction
from app.services.csv_import.transfer_detector import TransferDetector

logger = get_logger(__name__)

# The protocol does not document a maximum range per request; stay conservative.
CHUNK_DAYS = 60
REQUEST_TIMEOUT = 30.0
ALLOWED_HOST_SUFFIX = "simplefin.org"


class SimpleFINError(Exception):
    """Raised for any SimpleFIN failure. The message is safe to show to the user."""


@dataclass
class SFTransaction:
    id: str
    posted: date
    amount: Decimal  # signed: negative = money out
    description: str
    pending: bool = False
    raw: Dict = field(default_factory=dict)


@dataclass
class SFAccount:
    id: str
    name: str
    org_name: str
    currency: str
    balance: Optional[Decimal]
    transactions: List[SFTransaction] = field(default_factory=list)


@dataclass
class SFResult:
    accounts: List[SFAccount]
    errors: List[str]


def _check_https_simplefin_host(url: str, what: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https":
        raise SimpleFINError(f"{what} must use HTTPS")
    if host != ALLOWED_HOST_SUFFIX and not host.endswith("." + ALLOWED_HOST_SUFFIX):
        raise SimpleFINError(f"{what} must point to a simplefin.org host")


def claim_setup_token(setup_token: str) -> str:
    """Exchange a one-time Setup Token for an Access URL."""
    try:
        claim_url = base64.b64decode(setup_token.strip(), validate=False).decode().strip()
    except (binascii.Error, UnicodeDecodeError):
        raise SimpleFINError("Invalid setup token")
    # Guard against SSRF: only ever POST to the SimpleFIN Bridge.
    _check_https_simplefin_host(claim_url, "Claim URL")

    try:
        resp = httpx.post(claim_url, timeout=REQUEST_TIMEOUT)
    except httpx.HTTPError:
        raise SimpleFINError("Could not reach SimpleFIN Bridge")
    if resp.status_code == 403:
        raise SimpleFINError(
            "Setup token was already used or does not exist. Generate a new token; "
            "if you did not use this one, treat it as compromised."
        )
    if resp.status_code != 200:
        raise SimpleFINError(f"SimpleFIN claim failed (HTTP {resp.status_code})")

    access_url = resp.text.strip()
    _check_https_simplefin_host(access_url, "Access URL")
    return access_url


def _split_access_url(access_url: str) -> Tuple[str, Tuple[str, str]]:
    parts = urlsplit(access_url)
    if not parts.username or parts.password is None:
        raise SimpleFINError("Stored SimpleFIN access URL is invalid. Reconnect SimpleFIN.")
    host = parts.hostname or ""
    netloc = f"{host}:{parts.port}" if parts.port else host
    base = urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    return base, (unquote(parts.username), unquote(parts.password))


def _epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _dec(value) -> Optional[Decimal]:
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None


def _error_text(err) -> str:
    if isinstance(err, dict):
        return str(err.get("msg") or err.get("code") or "Unknown SimpleFIN error")
    return str(err)


class SimpleFINClient:
    def __init__(self, access_url: str):
        self._base, self._auth = _split_access_url(access_url)

    def _get_accounts(self, params: List[Tuple[str, str]]) -> dict:
        try:
            resp = httpx.get(
                f"{self._base}/accounts", params=params, auth=self._auth, timeout=REQUEST_TIMEOUT,
                follow_redirects=True,  # the developer guide's examples use `curl -L`
            )
        except httpx.HTTPError:
            raise SimpleFINError("Could not reach SimpleFIN Bridge")
        if resp.status_code == 403:
            raise SimpleFINError("SimpleFIN rejected the credentials. Reconnect SimpleFIN.")
        if resp.status_code == 402:
            raise SimpleFINError("SimpleFIN subscription payment required.")
        if resp.status_code != 200:
            raise SimpleFINError(f"SimpleFIN request failed (HTTP {resp.status_code})")
        try:
            return resp.json()
        except ValueError:
            raise SimpleFINError("SimpleFIN returned an invalid response")

    @staticmethod
    def _parse(data: dict) -> SFResult:
        orgs = {}
        for c in data.get("connections") or []:
            orgs[c.get("conn_id")] = c.get("org_name") or c.get("name") or ""

        errors = [_error_text(e) for e in (data.get("errlist") or [])]
        errors += [_error_text(e) for e in (data.get("errors") or [])]

        accounts: List[SFAccount] = []
        for a in data.get("accounts") or []:
            org = a.get("org") or {}
            org_name = (
                org.get("name") or org.get("domain")
                or orgs.get(a.get("conn_id")) or a.get("conn_name") or ""
            )
            txs: List[SFTransaction] = []
            for t in a.get("transactions") or []:
                amount = _dec(t.get("amount"))
                posted_epoch = t.get("posted")
                if amount is None or t.get("id") is None or not posted_epoch:
                    continue  # unparseable, or pending with posted == 0
                posted = datetime.fromtimestamp(int(posted_epoch), tz=timezone.utc).date()
                txs.append(SFTransaction(
                    id=str(t["id"]),
                    posted=posted,
                    amount=amount,
                    description=(t.get("description") or "").strip(),
                    pending=bool(t.get("pending", False)),
                    raw=t,
                ))
            accounts.append(SFAccount(
                id=str(a["id"]),
                name=a.get("name") or "",
                org_name=org_name,
                currency=str(a.get("currency") or "USD"),
                balance=_dec(a.get("balance")),
                transactions=txs,
            ))
        return SFResult(accounts=accounts, errors=errors)

    def fetch_balances(self) -> SFResult:
        """Accounts only (no transactions)."""
        return self._parse(self._get_accounts([("balances-only", "1")]))

    def fetch_transactions(self, start: date, end: date, account_ids: Optional[List[str]] = None) -> SFResult:
        """
        Fetch transactions for [start, end] inclusive, in CHUNK_DAYS windows.
        Pending transactions are never requested.
        """
        merged: Dict[str, SFAccount] = {}
        errors: List[str] = []
        seen: Dict[str, set] = {}

        cursor = start
        while cursor <= end:
            chunk_end = min(cursor + timedelta(days=CHUNK_DAYS - 1), end)
            params: List[Tuple[str, str]] = [
                ("start-date", str(_epoch(cursor))),
                ("end-date", str(_epoch(chunk_end + timedelta(days=1)))),  # end is exclusive
            ]
            for acc_id in account_ids or []:
                params.append(("account", acc_id))

            result = self._parse(self._get_accounts(params))
            for msg in result.errors:
                if msg not in errors:
                    errors.append(msg)
            for acc in result.accounts:
                target = merged.setdefault(acc.id, SFAccount(
                    id=acc.id, name=acc.name, org_name=acc.org_name,
                    currency=acc.currency, balance=acc.balance,
                ))
                ids = seen.setdefault(acc.id, set())
                for tx in acc.transactions:
                    if tx.pending or tx.id in ids:
                        continue
                    ids.add(tx.id)
                    target.transactions.append(tx)
            cursor = chunk_end + timedelta(days=1)

        return SFResult(accounts=list(merged.values()), errors=errors)


def to_parsed_transaction(tx: SFTransaction, account_type: Optional[str]) -> ParsedTransaction:
    """
    Normalize a SimpleFIN transaction into the app's ParsedTransaction convention:
    amount is always positive and the type carries direction (same as the CSV parsers).
    """
    desc_lower = tx.description.lower()
    is_transfer_like = any(kw in desc_lower for kw in TransferDetector.TRANSFER_KEYWORDS)
    is_refund_like = TransferDetector.is_refund(tx.description) or TransferDetector.is_cashback(tx.description)

    if account_type == "credit_card":
        if tx.amount < 0:
            tx_type = "expense"
        elif is_transfer_like or ("payment" in desc_lower and not is_refund_like):
            # Credits on a card described as a payment (e.g. "Payment Thank You") are bill payments
            tx_type = "card_payment"
        else:
            tx_type = "refund"
    else:
        if is_transfer_like:
            tx_type = "transfer"
        elif tx.amount < 0:
            tx_type = "expense"
        elif is_refund_like:
            tx_type = "refund"
        else:
            tx_type = "income"

    return ParsedTransaction(
        date=datetime(tx.posted.year, tx.posted.month, tx.posted.day),
        amount=abs(tx.amount),
        description=tx.description,
        transaction_type=tx_type,
        raw_data={"source": "simplefin", "simplefin_id": tx.id, **{k: v for k, v in tx.raw.items() if k != "extra"}},
        original_amount=tx.amount,
    )
