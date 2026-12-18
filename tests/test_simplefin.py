"""SimpleFIN sync tests: HTTP is mocked with httpx.MockTransport-style monkeypatching; DB is in-memory SQLite."""
import base64
import os
import time
from decimal import Decimal

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ["FT_DATABASE_URL"] = "sqlite://"

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
import app.models  # noqa: F401
import app.models.household_invitation  # noqa: F401  (not imported by app.models; needed for mapper config)
from app.models.account import Account, AccountType
from app.models.household import Household
from app.models.household_member import HouseholdMember, HouseholdRole
from app.models.transaction import Transaction
from app.models.user import User
from app.services import simplefin_client
from app.services.simplefin_client import SimpleFINError, claim_setup_token
from app.services.simplefin_sync import SimpleFINSyncService

ACCESS_URL = "https://user:pass@beta-bridge.simplefin.org/simplefin"


def _epoch(days_ago: int) -> int:
    return int(time.time()) - days_ago * 86400


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def world(db):
    me = User(email="a@x.com", username="a", hashed_password="x")
    wife = User(email="b@x.com", username="b", hashed_password="x")
    db.add_all([me, wife]); db.flush()
    hh = Household(name="Home", created_by_user_id=me.id); db.add(hh); db.flush()
    db.add_all([
        HouseholdMember(household_id=hh.id, user_id=me.id, role=HouseholdRole.ADMIN),
        HouseholdMember(household_id=hh.id, user_id=wife.id, role=HouseholdRole.MEMBER),
    ])
    checking = Account(user_id=me.id, name="Checking", account_type=AccountType.CHECKING)
    card = Account(user_id=me.id, name="Card", account_type=AccountType.CREDIT_CARD)
    joint = Account(user_id=me.id, household_id=hh.id, name="Joint", account_type=AccountType.CHECKING)
    db.add_all([checking, card, joint]); db.commit()
    return dict(me=me, wife=wife, checking=checking, card=card, joint=joint)


SF_PAYLOAD = {
    "errors": ["Chase: login needs attention"],
    "accounts": [
        {"id": "sf-chk", "name": "Checking", "org": {"name": "Bank"}, "currency": "USD", "balance": "100.00",
         "transactions": [
             {"id": "t1", "posted": _epoch(2), "amount": "-12.50", "description": "COFFEE SHOP"},
             {"id": "t2", "posted": _epoch(3), "amount": "2500.00", "description": "ACME PAYROLL"},
             {"id": "t3", "posted": 0, "amount": "-5.00", "description": "PENDING THING", "pending": True},
         ]},
        {"id": "sf-card", "name": "Card", "org": {"name": "Card Co"}, "currency": "USD", "balance": "-50",
         "transactions": [
             {"id": "c1", "posted": _epoch(1), "amount": "-40.00", "description": "GROCERY"},
             {"id": "c2", "posted": _epoch(1), "amount": "100.00", "description": "Payment Thank You"},
         ]},
    ],
}


@pytest.fixture(autouse=True)
def _fresh_fetch_cache():
    from app.services.simplefin_sync import clear_fetch_cache
    clear_fetch_cache()
    yield
    clear_fetch_cache()


@pytest.fixture(autouse=True)
def mock_http(monkeypatch):
    calls = []

    def fake_get(url, params=None, auth=None, timeout=None, follow_redirects=False):
        calls.append((url, params, auth))
        return httpx.Response(200, json=SF_PAYLOAD, request=httpx.Request("GET", url))

    monkeypatch.setattr(simplefin_client.httpx, "get", fake_get)
    return calls


def _connect(db, user):
    from app.models.simplefin_connection import SimpleFINConnection
    c = SimpleFINConnection(user_id=user.id); c.access_url = ACCESS_URL
    db.add(c); db.commit()


def test_claim_rejects_non_simplefin_host():
    token = base64.b64encode(b"https://evil.example.com/claim/abc").decode()
    with pytest.raises(SimpleFINError):
        claim_setup_token(token)
    http_token = base64.b64encode(b"http://bridge.simplefin.org/claim/abc").decode()
    with pytest.raises(SimpleFINError):
        claim_setup_token(http_token)


def test_claim_success(monkeypatch):
    monkeypatch.setattr(simplefin_client.httpx, "post",
                        lambda url, timeout=None: httpx.Response(200, text=ACCESS_URL + "\n", request=httpx.Request("POST", url)))
    token = base64.b64encode(b"https://beta-bridge.simplefin.org/simplefin/claim/abc").decode()
    assert claim_setup_token(token) == ACCESS_URL


def test_access_url_encrypted_at_rest(db, world):
    _connect(db, world["me"])
    from app.models.simplefin_connection import SimpleFINConnection
    row = db.query(SimpleFINConnection).one()
    assert "pass" not in row._access_url
    assert row.access_url == ACCESS_URL


def test_joint_account_single_syncer(db, world):
    _connect(db, world["me"]); _connect(db, world["wife"])
    me, wife = SimpleFINSyncService(db, world["me"]), SimpleFINSyncService(db, world["wife"])
    me.map_account("sf-chk", world["joint"].id)
    with pytest.raises(PermissionError):
        wife.map_account("sf-chk", world["joint"].id)
    listing = wife.list_accounts()["accounts"]
    chk = next(a for a in listing if a["simplefin_account_id"] == "sf-chk")
    assert chk["status"] == "synced_by_other" and chk["account_name"] == "Joint"
    # wife cannot map to someone's personal account
    with pytest.raises(LookupError):
        wife.map_account("sf-card", world["card"].id)


def test_preview_confirm_and_idempotency(db, world, mock_http):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    svc.map_account("sf-card", world["card"].id)

    prev = svc.preview()
    by_id = {t["simplefin_id"]: t for t in prev["transactions"]}
    assert set(by_id) == {"t1", "t2", "c1", "c2"}          # pending skipped
    assert by_id["t1"]["type"] == "expense" and by_id["t1"]["amount"] == 12.5
    assert by_id["t2"]["type"] == "income"
    assert by_id["c1"]["type"] == "expense"
    assert by_id["c2"]["type"] == "card_payment"
    assert prev["errors"] == ["Chase: login needs attention"]
    # pending=1 must never be requested
    assert all(("pending", "1") not in (p[1] or []) for p in mock_http)

    res = svc.confirm(excluded_ids=["t2"], type_overrides={"c2": "refund"})
    assert res["created"] == 3 and res["skipped"] == 1
    assert db.query(Transaction).count() == 3
    assert db.query(Transaction).filter_by(simplefin_id="c2").one().transaction_type.value == "refund"
    assert svc.get_connection().last_synced_at is not None

    again = svc.confirm(days=30)
    assert again["created"] == 1 and again["already_imported"] == 3   # only previously excluded t2
    assert db.query(Transaction).count() == 4


def test_possible_duplicate_vs_csv(db, world):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    from datetime import datetime, timezone
    day = datetime.fromtimestamp(_epoch(2), tz=timezone.utc)
    from app.models.transaction import TransactionType
    db.add(Transaction(user_id=world["me"].id, account_id=world["checking"].id,
                       transaction_type=TransactionType.EXPENSE, amount=Decimal("12.50"),
                       description="Coffee Shop #12", transaction_date=datetime(day.year, day.month, day.day)))
    db.commit()
    t1 = next(t for t in svc.preview()["transactions"] if t["simplefin_id"] == "t1")
    assert t1["possible_duplicate"] and not t1["is_duplicate"]


def test_confirm_rejects_foreign_category_and_bad_type(db, world):
    from app.models.category import Category
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    theirs = Category(user_id=world["wife"].id, name="Private"); db.add(theirs)
    glob = Category(user_id=world["wife"].id, name="Shared", is_global=True); db.add(glob)
    mine = Category(user_id=world["me"].id, name="Mine"); db.add(mine); db.commit()

    with pytest.raises(ValueError):
        svc.confirm(category_mappings={"t1": theirs.id})
    with pytest.raises(ValueError):
        svc.confirm(type_overrides={"t1": "bogus"})
    assert db.query(Transaction).count() == 0

    res = svc.confirm(category_mappings={"t1": glob.id, "t2": mine.id})
    assert res["created"] == 2
    assert db.query(Transaction).filter_by(simplefin_id="t1").one().category_id == glob.id


def test_confirm_tags_transactions_with_simplefin_source(db, world):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    svc.confirm()
    rows = db.query(Transaction).all()
    assert rows and all(t.source == "simplefin" for t in rows)


def test_transaction_source_defaults_to_manual(db, world):
    from datetime import datetime
    from app.models.transaction import TransactionType
    db.add(Transaction(user_id=world["me"].id, account_id=world["checking"].id,
                       transaction_type=TransactionType.EXPENSE, amount=Decimal("1.00"),
                       transaction_date=datetime(2026, 1, 1)))
    db.commit()
    assert db.query(Transaction).one().source == "manual"


def test_explicit_date_range_sent_to_simplefin(db, world, mock_http):
    from datetime import date
    from app.services.simplefin_client import _epoch as epoch
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)

    start, end = date(2026, 3, 1), date(2026, 3, 15)
    prev = svc.preview(start_date=start, end_date=end)
    assert prev["start_date"] == "2026-03-01" and prev["end_date"] == "2026-03-15"
    params = dict(mock_http[-1][1])
    assert params["start-date"] == str(epoch(start))
    assert params["end-date"] == str(epoch(date(2026, 3, 16)))  # end is exclusive


def test_end_date_only_and_future_end_clamped(db, world):
    from datetime import date, datetime, timedelta, timezone
    svc = SimpleFINSyncService(db, world["me"])
    today = datetime.now(timezone.utc).date()
    s, e = svc._requested_window(None, None, date(2026, 3, 15))
    assert e == date(2026, 3, 15) and s == e - timedelta(days=30)
    s, e = svc._requested_window(None, today - timedelta(days=5), today + timedelta(days=10))
    assert e == today


def test_invalid_date_ranges_rejected(db, world):
    from datetime import date
    svc = SimpleFINSyncService(db, world["me"])
    with pytest.raises(ValueError):
        svc._requested_window(None, date(2026, 3, 15), date(2026, 3, 1))
    with pytest.raises(ValueError):
        svc._requested_window(None, date(2024, 1, 1), date(2026, 1, 1))


def test_preview_then_confirm_reuses_one_fetch(db, world, mock_http):
    from app.services.simplefin_sync import clear_fetch_cache
    clear_fetch_cache()
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    mock_http.clear()

    svc.preview(days=30)
    n = len(mock_http)
    assert n >= 1
    svc.preview(days=30)                       # served from cache
    assert len(mock_http) == n
    res = svc.confirm(days=30)                 # confirm reuses the preview's fetch
    assert len(mock_http) == n and res["created"] == 2
    svc.preview(days=30, refresh=True)         # explicit refresh hits SimpleFIN again
    assert len(mock_http) == 2 * n


def test_client_follows_redirects(monkeypatch):
    seen = {}

    def fake_get(url, params=None, auth=None, timeout=None, follow_redirects=False):
        seen["follow"] = follow_redirects
        return httpx.Response(200, json={"accounts": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(simplefin_client.httpx, "get", fake_get)
    simplefin_client.SimpleFINClient(ACCESS_URL).fetch_balances()
    assert seen["follow"] is True


def _names(svc):
    return {a["simplefin_account_id"]: a["status"] for a in svc.list_accounts()["accounts"]}


def test_account_claimed_onto_personal_account_is_hidden_from_other_user(db, world):
    _connect(db, world["me"]); _connect(db, world["wife"])
    me, wife = SimpleFINSyncService(db, world["me"]), SimpleFINSyncService(db, world["wife"])
    assert set(_names(wife)) == {"sf-chk", "sf-card"}          # nothing claimed yet
    me.map_account("sf-card", world["card"].id)                 # my personal card
    assert _names(wife) == {"sf-chk": "unmapped"}               # hidden from her
    assert _names(me)["sf-card"] == "mapped"
    # and she cannot claim it directly either
    wife_acct = Account(user_id=world["wife"].id, name="Hers", account_type=AccountType.CREDIT_CARD)
    db.add(wife_acct); db.commit()
    with pytest.raises(PermissionError):
        wife.map_account("sf-card", wife_acct.id)


def test_account_claimed_onto_joint_account_stays_visible_as_synced_by_other(db, world):
    _connect(db, world["me"]); _connect(db, world["wife"])
    me, wife = SimpleFINSyncService(db, world["me"]), SimpleFINSyncService(db, world["wife"])
    me.map_account("sf-chk", world["joint"].id)
    assert _names(wife)["sf-chk"] == "synced_by_other"


def test_unmapping_releases_account_for_other_user(db, world):
    _connect(db, world["me"]); _connect(db, world["wife"])
    me, wife = SimpleFINSyncService(db, world["me"]), SimpleFINSyncService(db, world["wife"])
    me.map_account("sf-card", world["card"].id)
    me.map_account("sf-card", None)
    assert "sf-card" in _names(wife)


# ---- per-account synced range, account selection ---------------------------------------

from datetime import date as _d

CLEAN_PAYLOAD = {k: v for k, v in SF_PAYLOAD.items() if k != "errors"}


@pytest.fixture()
def clean_http(monkeypatch):
    """Like mock_http but with no SimpleFIN errors, so coverage may advance."""
    calls = []

    def fake_get(url, params=None, auth=None, timeout=None, follow_redirects=False):
        calls.append(dict(params or []) | {"_accounts": [v for k, v in (params or []) if k == "account"]})
        return httpx.Response(200, json=CLEAN_PAYLOAD, request=httpx.Request("GET", url))

    monkeypatch.setattr(simplefin_client.httpx, "get", fake_get)
    return calls


def _acct(synced_from=None, synced_to=None):
    return Account(user_id=1, name="A", account_type=AccountType.CHECKING,
                   simplefin_synced_from=synced_from, simplefin_synced_to=synced_to)


def test_plan_fetches_only_the_uncovered_part():
    plan = SimpleFINSyncService._plan_account
    # Synced through 1 Oct; asking 1 Aug..1 Dec -> only 1 Oct (minus 7-day overlap) onwards.
    window, segs = plan(_acct(_d(2026, 1, 1), _d(2026, 10, 1)), _d(2026, 8, 1), _d(2026, 12, 1), False)
    assert window == (_d(2026, 8, 1), _d(2026, 12, 1))
    assert segs == [(_d(2026, 9, 25), _d(2026, 12, 1))]


def test_plan_covers_gap_before_synced_range():
    plan = SimpleFINSyncService._plan_account
    _, segs = plan(_acct(_d(2026, 9, 1), _d(2026, 10, 1)), _d(2026, 8, 1), _d(2026, 12, 1), False)
    assert segs == [(_d(2026, 8, 1), _d(2026, 8, 31)), (_d(2026, 9, 25), _d(2026, 12, 1))]


def test_plan_fully_covered_and_unsynced_and_forced():
    plan = SimpleFINSyncService._plan_account
    covered = _acct(_d(2026, 1, 1), _d(2026, 10, 1))
    assert plan(covered, _d(2026, 3, 1), _d(2026, 8, 1), False)[1] == []          # nothing missing
    assert plan(_acct(), _d(2026, 8, 1), _d(2026, 12, 1), False)[1] == [(_d(2026, 8, 1), _d(2026, 12, 1))]
    assert plan(covered, _d(2026, 3, 1), _d(2026, 8, 1), True)[1] == [(_d(2026, 3, 1), _d(2026, 8, 1))]
    # since-last-sync: from the account's own synced date, or 30 days back if never synced
    assert plan(covered, None, _d(2026, 12, 1), False)[1] == [(_d(2026, 9, 25), _d(2026, 12, 1))]
    assert plan(_acct(), None, _d(2026, 12, 1), False)[1] == [(_d(2026, 11, 1), _d(2026, 12, 1))]


def test_coverage_extends_and_disjoint_window_replaces():
    a = _acct(_d(2026, 9, 1), _d(2026, 10, 1))
    SimpleFINSyncService._extend_coverage(a, _d(2026, 8, 1), _d(2026, 12, 1))
    assert (a.simplefin_synced_from, a.simplefin_synced_to) == (_d(2026, 8, 1), _d(2026, 12, 1))
    b = _acct(_d(2026, 1, 1), _d(2026, 2, 1))
    SimpleFINSyncService._extend_coverage(b, _d(2026, 6, 1), _d(2026, 7, 1))   # gap in between
    assert (b.simplefin_synced_from, b.simplefin_synced_to) == (_d(2026, 6, 1), _d(2026, 7, 1))


def test_confirm_records_coverage_and_next_sync_only_fetches_new_part(db, world, clean_http):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    today = _d.today()
    start, end = today - __import__("datetime").timedelta(days=60), today

    svc.confirm(start_date=start, end_date=end)
    db.refresh(world["checking"])
    assert (world["checking"].simplefin_synced_from, world["checking"].simplefin_synced_to) == (start, end)

    clean_http.clear()
    prev = svc.preview(start_date=start - __import__("datetime").timedelta(days=30), end_date=end)
    info = prev["accounts"][0]
    # earlier gap + overlap tail are requested, the middle is not
    assert len(info["fetch_ranges"]) == 2 and not info["up_to_date"]

    clean_http.clear()
    prev = svc.preview(start_date=start + __import__("datetime").timedelta(days=5),
                       end_date=end - __import__("datetime").timedelta(days=20), refresh=True)
    assert prev["accounts"][0]["up_to_date"] and clean_http == []               # no request made
    forced = svc.preview(start_date=start, end_date=end, ignore_synced=True, refresh=True)
    assert not forced["accounts"][0]["up_to_date"] and clean_http


def test_coverage_not_advanced_when_simplefin_reports_errors(db, world):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    res = svc.confirm(days=30)                      # default mock payload carries an error
    db.refresh(world["checking"])
    assert res["coverage_updated"] is False
    assert world["checking"].simplefin_synced_to is None


def test_account_selection_limits_what_is_fetched_and_validates(db, world, clean_http):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    svc.map_account("sf-card", world["card"].id)

    prev = svc.preview(days=30, account_ids=[world["card"].id])
    assert clean_http[-1]["_accounts"] == ["sf-card"]
    assert {t["account_id"] for t in prev["transactions"]} == {world["card"].id}
    with pytest.raises(ValueError):
        svc.preview(days=30, account_ids=[])
    with pytest.raises(ValueError):
        svc.preview(days=30, account_ids=[world["joint"].id])      # not linked


def test_unlinking_or_relinking_resets_coverage(db, world):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    svc.map_account("sf-chk", world["checking"].id)
    world["checking"].simplefin_synced_from, world["checking"].simplefin_synced_to = _d(2026, 1, 1), _d(2026, 2, 1)
    db.commit()
    assert svc.linked_accounts()[0]["synced_to"] == "2026-02-01"
    svc.map_account("sf-chk", world["checking"].id)                  # same link: kept
    db.refresh(world["checking"]); assert world["checking"].simplefin_synced_to == _d(2026, 2, 1)
    svc.map_account("sf-card", world["checking"].id)                 # different bank account: reset
    db.refresh(world["checking"]); assert world["checking"].simplefin_synced_to is None


# ---- security hardening ----------------------------------------------------------------

def test_map_rejects_simplefin_id_not_on_callers_connection(db, world):
    _connect(db, world["me"])
    svc = SimpleFINSyncService(db, world["me"])
    with pytest.raises(LookupError):
        svc.map_account("sf-someone-elses", world["checking"].id)
    db.refresh(world["checking"])
    assert world["checking"].simplefin_account_id is None


def test_map_requires_a_connection(db, world):
    svc = SimpleFINSyncService(db, world["wife"])           # wife never connected
    with pytest.raises(SimpleFINError):
        svc.map_account("sf-chk", world["joint"].id)


def test_removed_household_member_loses_sync_access_and_claim_is_released(db, world):
    _connect(db, world["me"]); _connect(db, world["wife"])
    me, wife = SimpleFINSyncService(db, world["me"]), SimpleFINSyncService(db, world["wife"])
    wife.map_account("sf-chk", world["joint"].id)
    assert "sf-chk" in wife._mapped_accounts()

    # wife leaves the household
    db.query(HouseholdMember).filter_by(user_id=world["wife"].id).delete()
    db.commit()

    assert wife._mapped_accounts() == {}                     # can no longer sync into the joint account
    assert wife.linked_accounts() == []
    me.map_account("sf-chk", world["joint"].id)              # her stale claim no longer blocks me
    db.refresh(world["joint"])
    assert world["joint"].simplefin_user_id == world["me"].id
