"""Password reset flow: token issuance, single use, expiry, enumeration safety, session invalidation."""
import asyncio
import os
import time
from datetime import datetime, timedelta, timezone

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ["FT_DATABASE_URL"] = "sqlite://"

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.auth import ForgotPasswordRequest, ResetPasswordRequest, forgot_password, reset_password
from app.api.dependencies import get_current_user
from app.core.database import Base
from app.core.security import create_access_token, get_password_hash, verify_password
import app.models  # noqa: F401
import app.models.household, app.models.household_member, app.models.household_invitation  # noqa: F401,E401
from app.models.password_reset_token import PasswordResetToken
from app.models.user import User
from app.services import email_service, password_reset_service


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = User(email="Me@Example.com", username="me", hashed_password=get_password_hash("old-password"))
    db.add(u); db.commit()
    return u


def _request(db, email):
    bg = BackgroundTasks()
    resp = asyncio.run(forgot_password(ForgotPasswordRequest(email=email), bg, db))
    return resp, bg


def _token_for(db, email="me@example.com"):
    result = password_reset_service.create_reset_token(db, email)
    assert result is not None
    return result[1]


def test_forgot_password_response_is_identical_for_known_and_unknown_email(db, user):
    known, bg_known = _request(db, "me@example.com")
    unknown, bg_unknown = _request(db, "nobody@example.com")
    assert known == unknown
    assert len(bg_known.tasks) == 1 and len(bg_unknown.tasks) == 0


def test_email_lookup_is_case_insensitive_and_skips_inactive(db, user):
    assert password_reset_service.create_reset_token(db, "ME@EXAMPLE.COM") is not None
    user.is_active = False; db.commit()
    assert password_reset_service.create_reset_token(db, "me@example.com") is None


def test_only_hash_is_stored_and_token_resets_password_once(db, user):
    token = _token_for(db)
    assert db.query(PasswordResetToken).one().token_hash != token
    asyncio.run(reset_password(ResetPasswordRequest(token=token, new_password="brand-new-pass"), db))
    db.refresh(user)
    assert verify_password("brand-new-pass", user.hashed_password)
    with pytest.raises(HTTPException) as e:  # single use
        asyncio.run(reset_password(ResetPasswordRequest(token=token, new_password="another-pass-1"), db))
    assert e.value.status_code == 400


def test_expired_and_unknown_tokens_rejected(db, user):
    token = _token_for(db)
    rec = db.query(PasswordResetToken).one()
    rec.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1); db.commit()
    assert password_reset_service.reset_password(db, token, "brand-new-pass") is False
    assert password_reset_service.reset_password(db, "x" * 43, "brand-new-pass") is False
    db.refresh(user)
    assert verify_password("old-password", user.hashed_password)


def test_new_request_invalidates_previous_link_and_is_rate_limited(db, user):
    first = _token_for(db)
    assert password_reset_service.create_reset_token(db, "me@example.com") is None  # within 60s
    rec = db.query(PasswordResetToken).one()
    rec.created_at = datetime.now(timezone.utc) - timedelta(minutes=5); db.commit()
    second = _token_for(db)
    assert password_reset_service.reset_password(db, first, "brand-new-pass") is False
    assert password_reset_service.reset_password(db, second, "brand-new-pass") is True


def test_short_password_rejected_by_schema():
    with pytest.raises(Exception):
        ResetPasswordRequest(token="t" * 43, new_password="short")


def test_reset_signs_out_existing_sessions_but_not_new_ones(db, user):
    old = create_access_token({"sub": str(user.id)})
    assert asyncio.run(get_current_user(old, db)).id == user.id
    time.sleep(1.1)
    assert password_reset_service.reset_password(db, _token_for(db), "brand-new-pass")
    with pytest.raises(HTTPException) as e:
        asyncio.run(get_current_user(old, db))
    assert e.value.status_code == 401
    new = create_access_token({"sub": str(user.id)})
    assert asyncio.run(get_current_user(new, db)).id == user.id


def test_link_is_logged_when_alfred_unconfigured_and_emailed_when_configured(db, user, monkeypatch):
    sent = []
    monkeypatch.setattr(email_service, "send_email", lambda to, subject, html: sent.append((to, html)) or True)
    monkeypatch.setattr(email_service.settings, "ALFRED_URL", "")
    password_reset_service.deliver_reset_link("me@example.com", "me", "tok123")
    assert sent == []
    monkeypatch.setattr(email_service.settings, "ALFRED_URL", "http://alfred:3002")
    monkeypatch.setattr(email_service.settings, "ALFRED_API_KEY", "k")
    password_reset_service.deliver_reset_link("me@example.com", "<b>me</b>", "tok123")
    assert sent and "/reset-password?token=tok123" in sent[0][1]
    assert "<b>me</b>" not in sent[0][1]  # username is HTML-escaped


def test_send_email_posts_to_alfred_with_api_key(monkeypatch):
    calls = {}

    class Resp:
        def raise_for_status(self):
            pass

    def fake_post(url, headers, json, timeout):
        calls.update(url=url, headers=headers, json=json)
        return Resp()

    monkeypatch.setattr(email_service.settings, "ALFRED_URL", "http://alfred:3002/")
    monkeypatch.setattr(email_service.settings, "ALFRED_API_KEY", "secret-key")
    monkeypatch.setattr(email_service.httpx, "post", fake_post)
    assert email_service.send_email("a@x.com", "Hi", "<p>x</p>") is True
    assert calls["url"] == "http://alfred:3002/send-email"
    assert calls["headers"] == {"x-api-key": "secret-key"}
    assert calls["json"] == {"to": "a@x.com", "subject": "Hi", "html": "<p>x</p>"}


def test_send_email_failure_returns_false_without_raising(monkeypatch):
    def boom(*a, **k):
        raise email_service.httpx.ConnectError("down")

    monkeypatch.setattr(email_service.settings, "ALFRED_URL", "http://alfred:3002")
    monkeypatch.setattr(email_service.settings, "ALFRED_API_KEY", "k")
    monkeypatch.setattr(email_service.httpx, "post", boom)
    assert email_service.send_email("a@x.com", "Hi", "<p>x</p>") is False
