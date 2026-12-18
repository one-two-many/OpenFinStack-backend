"""
SimpleFIN sync orchestration: account mapping, preview and confirm.

Joint-account rule: a joint (household) account can be synced by only ONE household member.
That user is recorded in accounts.simplefin_user_id; every other member sees the SimpleFIN
account as "synced_by_other" and cannot map or sync it.
"""
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.models.account import Account
from app.models.category import Category
from app.models.simplefin_connection import SimpleFINConnection
from app.models.transaction import Transaction, TransactionSource, TransactionType
from app.models.user import User
from app.services import household_service
from app.services.csv_import.base_parser import ParsedTransaction
from app.services.csv_import.category_suggester import CategorySuggester
from app.services.csv_import.transfer_detector import TransferDetector
from app.services.simplefin_client import (
    SFAccount, SFResult, SimpleFINClient, SimpleFINError, claim_setup_token, to_parsed_transaction,
)

logger = get_logger(__name__)

DEFAULT_SYNC_DAYS = 30
OVERLAP_DAYS = 7  # re-fetch a little before the last sync to catch late-posting transactions
MAX_SYNC_DAYS = 365

# SimpleFIN asks for ~24 requests/day. Preview and confirm would otherwise each re-fetch the same
# window, so the raw fetch result is cached briefly (in-process, per user + window + accounts).
# Duplicate detection and categorization still run fresh on every call; only the bank fetch is reused.
FETCH_CACHE_TTL_SECONDS = 300
_fetch_cache: Dict[tuple, tuple[float, SFResult]] = {}
_fetch_cache_lock = threading.Lock()


def _cache_get(key: tuple) -> Optional[SFResult]:
    with _fetch_cache_lock:
        entry = _fetch_cache.get(key)
        if entry and time.monotonic() - entry[0] < FETCH_CACHE_TTL_SECONDS:
            return entry[1]
        _fetch_cache.pop(key, None)
        return None


def _cache_put(key: tuple, result: SFResult) -> None:
    now = time.monotonic()
    with _fetch_cache_lock:
        for k in [k for k, (ts, _) in _fetch_cache.items() if now - ts >= FETCH_CACHE_TTL_SECONDS]:
            del _fetch_cache[k]
        _fetch_cache[key] = (now, result)


def clear_fetch_cache(user_id: Optional[int] = None) -> None:
    with _fetch_cache_lock:
        for k in [k for k in _fetch_cache if user_id is None or k[0] == user_id]:
            del _fetch_cache[k]


_TYPE_MAP = {
    "income": TransactionType.INCOME,
    "expense": TransactionType.EXPENSE,
    "transfer": TransactionType.TRANSFER,
    "card_payment": TransactionType.CARD_PAYMENT,
    "refund": TransactionType.REFUND,
}


class SimpleFINSyncService:
    def __init__(self, db: Session, user: User):
        self.db = db
        self.user = user

    # ---- connection -------------------------------------------------------------------

    def get_connection(self) -> Optional[SimpleFINConnection]:
        return self.db.query(SimpleFINConnection).filter(SimpleFINConnection.user_id == self.user.id).first()

    def connect(self, setup_token: str) -> SimpleFINConnection:
        access_url = claim_setup_token(setup_token)
        conn = self.get_connection()
        if conn is None:
            conn = SimpleFINConnection(user_id=self.user.id)
            self.db.add(conn)
        conn.access_url = access_url
        conn.last_error = None
        self.db.commit()
        self.db.refresh(conn)
        return conn

    def disconnect(self) -> None:
        # Unlink this user's account mappings; imported transactions are kept.
        self.db.query(Account).filter(Account.simplefin_user_id == self.user.id).update(
            {
                Account.simplefin_account_id: None, Account.simplefin_user_id: None,
                Account.simplefin_synced_from: None, Account.simplefin_synced_to: None,
            }
        )
        conn = self.get_connection()
        if conn:
            self.db.delete(conn)
        self.db.commit()

    def _client(self) -> SimpleFINClient:
        conn = self.get_connection()
        if conn is None:
            raise SimpleFINError("SimpleFIN is not connected")
        url = conn.access_url
        if not url:
            raise SimpleFINError("Stored SimpleFIN credentials could not be decrypted. Reconnect SimpleFIN.")
        return SimpleFINClient(url)

    def _record_error(self, message: Optional[str]) -> None:
        conn = self.get_connection()
        if conn:
            conn.last_error = (message or None) and message[:500]
            self.db.commit()

    # ---- account mapping --------------------------------------------------------------

    def _balances(self, refresh: bool = False) -> SFResult:
        """Account list from SimpleFIN. Cached briefly so linking an account right after listing
        them doesn't spend another request from the daily quota."""
        key = (self.user.id, "balances")
        result = None if refresh else _cache_get(key)
        if result is None:
            try:
                result = self._client().fetch_balances()
            except SimpleFINError as e:
                self._record_error(str(e))
                raise
            _cache_put(key, result)
        return result

    def list_accounts(self) -> Dict:
        result = self._balances(refresh=True)

        household_ids = household_service.get_user_household_ids(self.db, self.user.id)
        mine_by_id = self._mapped_accounts()
        out = []
        for sf in result.accounts:
            mine = mine_by_id.get(sf.id)
            other = None
            if mine is None:
                claimed = [
                    a for a in (
                        self.db.query(Account)
                        .filter(Account.simplefin_account_id == sf.id, Account.simplefin_user_id != self.user.id)
                        .all()
                    )
                    if self._claim_is_live(a)
                ]
                other = next((a for a in claimed if a.household_id in household_ids), None)
                if claimed and other is None:
                    # Claimed by someone else onto a personal account: hide it entirely so
                    # users only ever see their own or shared (household) accounts.
                    continue
            out.append({
                "simplefin_account_id": sf.id,
                "name": sf.name,
                "org_name": sf.org_name,
                "currency": sf.currency,
                "balance": float(sf.balance) if sf.balance is not None else None,
                "status": "mapped" if mine else ("synced_by_other" if other else "unmapped"),
                "account_id": mine.id if mine else (other.id if other else None),
                "account_name": mine.name if mine else (other.name if other else None),
            })
        return {"accounts": out, "errors": result.errors}

    @staticmethod
    def _unlink(account: Account) -> None:
        account.simplefin_account_id = None
        account.simplefin_user_id = None
        account.simplefin_synced_from = None
        account.simplefin_synced_to = None

    def map_account(self, simplefin_account_id: str, account_id: Optional[int]) -> None:
        """Link a SimpleFIN account to a local account (or unlink it when account_id is None)."""
        # Free any existing mapping of this SimpleFIN account for this user.
        existing = (
            self.db.query(Account)
            .filter(Account.simplefin_user_id == self.user.id, Account.simplefin_account_id == simplefin_account_id)
            .all()
        )

        if account_id is None:
            for acc in existing:
                self._unlink(acc)
            self.db.commit()
            return

        account = self.db.query(Account).filter(Account.id == account_id).first()
        if account is None or not household_service.can_view_account(self.db, account, self.user.id):
            raise LookupError("Account not found or you don't have permission to access it")

        # The id must belong to THIS user's SimpleFIN connection. Otherwise anyone could link an
        # id they merely know and lock the real owner out of it. Raises SimpleFINError if
        # SimpleFIN is not connected.
        if not any(sf.id == simplefin_account_id for sf in self._balances().accounts):
            raise LookupError("That SimpleFIN account was not found on your connection")

        # A SimpleFIN account can only be claimed by one user at a time. Links whose owner has
        # since lost access to the local account (e.g. left the household) are ignored.
        claimed_by_other = any(
            self._claim_is_live(a)
            for a in self.db.query(Account)
            .filter(Account.simplefin_account_id == simplefin_account_id, Account.simplefin_user_id != self.user.id)
            .all()
        )
        if claimed_by_other:
            raise PermissionError("This SimpleFIN account is already linked by another user")

        # Joint-account rule: only one household member may sync a given account.
        if (
            account.simplefin_user_id is not None
            and account.simplefin_user_id != self.user.id
            and self._claim_is_live(account)
        ):
            raise PermissionError("This account is already synced by another household member")

        for acc in existing:
            if acc.id != account.id:
                self._unlink(acc)
        self.db.flush()
        if account.simplefin_account_id != simplefin_account_id:
            account.simplefin_synced_from = account.simplefin_synced_to = None  # different bank account
        account.simplefin_account_id = simplefin_account_id
        account.simplefin_user_id = self.user.id
        self.db.commit()

    # ---- sync -------------------------------------------------------------------------

    def _requested_window(
        self,
        days: Optional[int],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> tuple[Optional[date], date]:
        """
        Resolve what the user asked for as (start, end), both inclusive.

        start is None for "since last sync": each account then starts from its own last synced
        date. An explicit start_date/end_date takes precedence over `days`. A missing end defaults
        to today, a missing start to DEFAULT_SYNC_DAYS before the end. Future end dates are
        clamped to today, and the span is capped at MAX_SYNC_DAYS.
        """
        today = datetime.now(timezone.utc).date()
        if start_date is not None or end_date is not None:
            end = min(end_date or today, today)
            start = start_date or (end - timedelta(days=DEFAULT_SYNC_DAYS))
            if start > end:
                raise ValueError("start_date must be on or before end_date")
            if (end - start).days > MAX_SYNC_DAYS:
                raise ValueError(f"Date range cannot exceed {MAX_SYNC_DAYS} days")
            return start, end
        if days is not None:
            days = max(1, min(days, MAX_SYNC_DAYS))
            return today - timedelta(days=days), today
        return None, today

    @staticmethod
    def _plan_account(
        account: Account, start: Optional[date], end: date, ignore_synced: bool
    ) -> tuple[tuple[date, date], List[tuple[date, date]]]:
        """
        Work out what to fetch for one account.

        Returns (window, segments): `window` is the range the user effectively asked for on this
        account, `segments` the sub-ranges not already covered by the account's synced range.
        The last OVERLAP_DAYS of the synced range are re-fetched to catch late-posting
        transactions (duplicates are skipped by SimpleFIN transaction id).
        """
        cs, ce = account.simplefin_synced_from, account.simplefin_synced_to
        has_coverage = cs is not None and ce is not None and not ignore_synced

        if start is None:  # "since last sync"
            s = ce - timedelta(days=OVERLAP_DAYS - 1) if has_coverage else end - timedelta(days=DEFAULT_SYNC_DAYS)
            s = min(s, end)
            return (s, end), [(s, end)]

        if not has_coverage:
            return (start, end), [(start, end)]

        segments: List[tuple[date, date]] = []
        if start < cs:
            segments.append((start, min(end, cs - timedelta(days=1))))
        right_start = max(start, cs, ce - timedelta(days=OVERLAP_DAYS - 1))
        if right_start <= end:
            segments.append((right_start, end))
        merged: List[tuple[date, date]] = []
        for seg in segments:
            if merged and seg[0] <= merged[-1][1] + timedelta(days=1):
                merged[-1] = (merged[-1][0], max(merged[-1][1], seg[1]))
            else:
                merged.append(seg)
        return (start, end), merged

    @staticmethod
    def _extend_coverage(account: Account, start: date, end: date) -> None:
        """Record that [start, end] was imported. A disjoint window replaces the old range, so we
        never claim coverage of a gap we didn't fetch."""
        cs, ce = account.simplefin_synced_from, account.simplefin_synced_to
        one_day = timedelta(days=1)
        if cs is None or ce is None or start > ce + one_day or end < cs - one_day:
            account.simplefin_synced_from, account.simplefin_synced_to = start, end
        else:
            account.simplefin_synced_from, account.simplefin_synced_to = min(cs, start), max(ce, end)

    def linked_accounts(self) -> List[Dict]:
        """Accounts this user has linked to SimpleFIN, with their synced range. Local DB only
        (no SimpleFIN request), so the picker costs nothing against the daily quota."""
        rows = sorted(self._mapped_accounts().values(), key=lambda a: (a.name or "").lower())
        return [
            {
                "account_id": a.id,
                "name": a.name,
                "simplefin_account_id": a.simplefin_account_id,
                "synced_from": a.simplefin_synced_from.isoformat() if a.simplefin_synced_from else None,
                "synced_to": a.simplefin_synced_to.isoformat() if a.simplefin_synced_to else None,
            }
            for a in rows
        ]

    def _select_accounts(self, account_ids: Optional[List[int]]) -> Dict[str, Account]:
        mapped = self._mapped_accounts()
        if not mapped:
            raise SimpleFINError("No SimpleFIN accounts are mapped yet. Map at least one account first.")
        if account_ids is None:
            return mapped
        wanted = set(account_ids)
        if not wanted:
            raise ValueError("Select at least one account to sync")
        selected = {sf_id: a for sf_id, a in mapped.items() if a.id in wanted}
        if len(selected) != len(wanted):
            raise ValueError("One or more selected accounts are not linked to SimpleFIN")
        return selected

    def _fetch_cached(self, start: date, end: date, sf_ids: List[str], refresh: bool) -> SFResult:
        cache_key = (self.user.id, start, end, tuple(sorted(sf_ids)))
        result = None if refresh else _cache_get(cache_key)
        if result is None:
            try:
                result = self._client().fetch_transactions(start, end, account_ids=list(sf_ids))
            except SimpleFINError as e:
                self._record_error(str(e))
                raise
            _cache_put(cache_key, result)
        return result

    def _mapped_accounts(self) -> Dict[str, Account]:
        rows = (
            self.db.query(Account)
            .filter(Account.simplefin_user_id == self.user.id, Account.simplefin_account_id.isnot(None))
            .all()
        )
        # Re-check access on every use: someone removed from a household must not keep syncing
        # into (or reading) its joint account through a link they made earlier.
        return {
            a.simplefin_account_id: a
            for a in rows
            if household_service.can_view_account(self.db, a, self.user.id)
        }

    def _claim_is_live(self, account: Account) -> bool:
        """A link only counts while the user who made it can still access the account."""
        return account.simplefin_user_id is not None and household_service.can_view_account(
            self.db, account, account.simplefin_user_id
        )

    def _find_duplicate(self, account_id: int, parsed: ParsedTransaction) -> tuple[bool, bool]:
        """Returns (is_duplicate, possible_duplicate) against transactions already in the account."""
        day = parsed.date.date()
        same = (
            self.db.query(Transaction.description)
            .filter(
                Transaction.account_id == account_id,
                func.date(Transaction.transaction_date) == day,
                Transaction.amount == parsed.amount,
            )
            .all()
        )
        if not same:
            return False, False
        wanted = (parsed.description or "").strip().lower()
        if any((d[0] or "").strip().lower() == wanted for d in same):
            return True, False
        return False, True

    def _collect(
        self,
        days: Optional[int],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        refresh: bool = False,
        account_ids: Optional[List[int]] = None,
        ignore_synced: bool = False,
    ) -> Dict:
        """Fetch and normalize new transactions for the selected accounts.

        Each account only fetches the part of the requested range its synced range doesn't
        already cover (unless ignore_synced), so accounts may use different date windows.
        """
        mapped = self._select_accounts(account_ids)
        start, end = self._requested_window(days, start_date, end_date)

        plans = {
            sf_id: self._plan_account(acc, start, end, ignore_synced) for sf_id, acc in mapped.items()
        }
        # Accounts needing the same segment share one request.
        groups: Dict[tuple[date, date], List[str]] = {}
        for sf_id, (_, segments) in plans.items():
            for seg in segments:
                groups.setdefault(seg, []).append(sf_id)

        merged: Dict[str, SFAccount] = {}
        errors: List[str] = []
        seen: Dict[str, set] = {}
        for (seg_start, seg_end), sf_ids in sorted(groups.items()):
            result = self._fetch_cached(seg_start, seg_end, sf_ids, refresh)
            for msg in result.errors:
                if msg not in errors:
                    errors.append(msg)
            for acc in result.accounts:
                if acc.id not in sf_ids:
                    continue
                target = merged.setdefault(acc.id, SFAccount(
                    id=acc.id, name=acc.name, org_name=acc.org_name,
                    currency=acc.currency, balance=acc.balance,
                ))
                ids = seen.setdefault(acc.id, set())
                for tx in acc.transactions:
                    if tx.id not in ids:
                        ids.add(tx.id)
                        target.transactions.append(tx)

        suggester = CategorySuggester(self.db, self.user.id)
        detector = TransferDetector(self.db, self.user.id)

        items = []
        already_imported = 0
        for sf in merged.values():
            account = mapped[sf.id]
            account_type = account.account_type.value if account.account_type else None
            ids = [t.id for t in sf.transactions]
            known = set()
            if ids:
                known = {
                    r[0] for r in self.db.query(Transaction.simplefin_id)
                    .filter(Transaction.account_id == account.id, Transaction.simplefin_id.in_(ids))
                    .all()
                }
            for tx in sorted(sf.transactions, key=lambda t: (t.posted, t.id)):
                if tx.id in known:
                    already_imported += 1
                    continue
                parsed = to_parsed_transaction(tx, account_type)
                is_dup, possible_dup = self._find_duplicate(account.id, parsed)

                suggestion = suggester.suggest_category(parsed.description) if parsed.description else None
                candidate = detector.detect_transfer(parsed, account.id)
                items.append({
                    "simplefin_id": tx.id,
                    "account_id": account.id,
                    "account_name": account.name,
                    "date": parsed.date.isoformat(),
                    "description": parsed.description,
                    "amount": float(parsed.amount),
                    "original_amount": float(parsed.original_amount),
                    "type": parsed.transaction_type,
                    "suggested_category_id": suggestion[0] if suggestion else None,
                    "suggested_category": suggestion[1] if suggestion else None,
                    "is_duplicate": is_dup,
                    "possible_duplicate": possible_dup,
                    "is_transfer_candidate": candidate is not None,
                    "transfer_target_account_id": candidate.target_account_id if candidate else None,
                    "transfer_target_account": candidate.target_account_name if candidate else None,
                    "_parsed": parsed,
                })
        return {
            "start": min((w[0] for w, _ in plans.values()), default=end), "end": end,
            "items": items, "already_imported": already_imported, "errors": errors,
            "plans": plans, "returned": set(merged.keys()),
        }

    def preview(
        self,
        days: Optional[int] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        refresh: bool = False,
        account_ids: Optional[List[int]] = None,
        ignore_synced: bool = False,
    ) -> Dict:
        """`refresh=True` bypasses the fetch cache and re-queries SimpleFIN."""
        data = self._collect(days, start_date, end_date, refresh=refresh,
                             account_ids=account_ids, ignore_synced=ignore_synced)
        items = [{k: v for k, v in i.items() if k != "_parsed"} for i in data["items"]]
        by_sf_id = self._mapped_accounts()
        account_info = [
            {
                "account_id": acc.id,
                "name": acc.name,
                "synced_from": acc.simplefin_synced_from.isoformat() if acc.simplefin_synced_from else None,
                "synced_to": acc.simplefin_synced_to.isoformat() if acc.simplefin_synced_to else None,
                "fetch_ranges": [{"start": a.isoformat(), "end": b.isoformat()} for a, b in segments],
                "up_to_date": not segments,
            }
            for sf_id, (_, segments) in data["plans"].items()
            for acc in [by_sf_id[sf_id]]
        ]
        return {
            "accounts": account_info,
            "start_date": data["start"].isoformat(),
            "end_date": data["end"].isoformat(),
            "total_transactions": len(items),
            "duplicate_count": sum(1 for i in items if i["is_duplicate"]),
            "already_imported": data["already_imported"],
            "transactions": items,
            "errors": data["errors"],
        }

    def confirm(
        self,
        days: Optional[int] = None,
        category_mappings: Optional[Dict[str, Optional[int]]] = None,
        type_overrides: Optional[Dict[str, str]] = None,
        excluded_ids: Optional[List[str]] = None,
        skip_duplicates: bool = True,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        account_ids: Optional[List[int]] = None,
        ignore_synced: bool = False,
    ) -> Dict:
        """
        Re-fetch (so the server never trusts client-supplied amounts) and import,
        applying the user's reviewed categories/types keyed by SimpleFIN transaction id.
        """
        category_mappings = category_mappings or {}
        type_overrides = type_overrides or {}
        excluded = set(excluded_ids or [])

        # Never trust client-supplied foreign keys: categories must be the user's own or global.
        requested = {c for c in category_mappings.values() if c is not None}
        if requested:
            allowed = {
                r[0] for r in self.db.query(Category.id)
                .filter(Category.id.in_(requested), or_(Category.user_id == self.user.id, Category.is_global == True))  # noqa: E712
                .all()
            }
            if requested - allowed:
                raise ValueError("One or more categories were not found")
        bad_types = set(type_overrides.values()) - set(_TYPE_MAP)
        if bad_types:
            raise ValueError(f"Invalid transaction type: {sorted(bad_types)[0]}")

        data = self._collect(days, start_date, end_date,
                             account_ids=account_ids, ignore_synced=ignore_synced)
        created = skipped = errors = 0

        for item in data["items"]:
            sid = item["simplefin_id"]
            if sid in excluded or (skip_duplicates and item["is_duplicate"]):
                skipped += 1
                continue

            parsed: ParsedTransaction = item["_parsed"]
            type_str = type_overrides.get(sid, parsed.transaction_type)
            tx_type = _TYPE_MAP[type_str]
            category_id = category_mappings[sid] if sid in category_mappings else item["suggested_category_id"]
            transfer_to = item["transfer_target_account_id"] if tx_type == TransactionType.TRANSFER else None

            try:
                with self.db.begin_nested():
                    self.db.add(Transaction(
                        user_id=self.user.id,
                        account_id=item["account_id"],
                        category_id=category_id,
                        transaction_type=tx_type,
                        amount=parsed.amount,
                        description=parsed.description,
                        transaction_date=parsed.date,
                        transfer_to_account_id=transfer_to,
                        raw_data=parsed.raw_data,
                        simplefin_id=sid,
                        source=TransactionSource.SIMPLEFIN.value,
                    ))
                created += 1
            except IntegrityError:
                skipped += 1  # unique (account_id, simplefin_id): already imported concurrently
            except Exception as e:
                logger.warning("simplefin_import_row_failed", error_type=type(e).__name__, simplefin_id=sid)
                errors += 1

        # Advance each account's synced range, but only if SimpleFIN reported no errors: an error
        # (e.g. a bank needing re-login) may mean transactions are missing, and we must not mark
        # that range as done.
        coverage_updated = not data["errors"]
        if coverage_updated:
            selected = self._mapped_accounts()
            for sf_id, (window, _) in data["plans"].items():
                if sf_id in data["returned"] or not data["plans"][sf_id][1]:
                    self._extend_coverage(selected[sf_id], window[0], window[1])

        conn = self.get_connection()
        try:
            if conn:
                conn.last_synced_at = datetime.now(timezone.utc)
                conn.last_error = None
            self.db.commit()
        except Exception as e:
            self.db.rollback()
            logger.error("simplefin_commit_failed", error_type=type(e).__name__)
            raise SimpleFINError("Failed to save synced transactions")

        clear_fetch_cache(self.user.id)  # last_synced_at moved; next sync should fetch fresh data
        logger.info("simplefin_sync_complete", user_id=self.user.id, created=created, skipped=skipped, errors=errors)
        return {
            "created": created,
            "skipped": skipped,
            "errors": errors,
            "already_imported": data["already_imported"],
            "simplefin_errors": data["errors"],
            "coverage_updated": coverage_updated,
        }
