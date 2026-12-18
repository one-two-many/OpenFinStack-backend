"""Password reset: issue single-use, expiring tokens and apply a new password."""
import hashlib
import html
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import get_password_hash
from app.models.password_reset_token import PasswordResetToken
from app.models.user import User
from app.services import email_service

logger = get_logger(__name__)

# Don't issue another token if one was issued this recently (basic abuse/spam guard)
MIN_SECONDS_BETWEEN_REQUESTS = 60


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _reset_link(token: str) -> str:
    return f"{settings.FRONTEND_URL.rstrip('/')}/reset-password?token={token}"


def create_reset_token(db: Session, email: str) -> Optional[tuple[User, str]]:
    """Create a reset token for an active user with this email.

    Returns (user, raw_token), or None when there is no such user or a token was
    issued very recently. The caller must respond identically either way so the
    endpoint can't be used to discover which emails are registered.
    """
    user = (
        db.query(User)
        .filter(func.lower(User.email) == email.strip().lower(), User.is_active.is_(True))
        .first()
    )
    if user is None:
        return None

    now = datetime.now(timezone.utc)
    recent = (
        db.query(PasswordResetToken)
        .filter(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.created_at > now - timedelta(seconds=MIN_SECONDS_BETWEEN_REQUESTS),
        )
        .first()
    )
    if recent is not None:
        return None

    # Only the newest link works
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)
    ).update({PasswordResetToken.used_at: now})

    token = secrets.token_urlsafe(32)
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=_hash(token),
            expires_at=now + timedelta(minutes=settings.PASSWORD_RESET_EXPIRE_MINUTES),
            created_at=now,
        )
    )
    db.commit()
    return user, token


def deliver_reset_link(email: str, username: str, token: str) -> None:
    """Email the link via Alfred, or log it when email isn't configured (self-hosted fallback)."""
    link = _reset_link(token)
    if not email_service.email_configured():
        # Operator-visible only; the response to the requester never contains the link.
        logger.warning("password_reset_link_not_emailed_email_unconfigured", username=username, link=link)
        return
    minutes = settings.PASSWORD_RESET_EXPIRE_MINUTES
    safe_link = html.escape(link, quote=True)
    body = (
        f"<p>Hi {html.escape(username)},</p>"
        f"<p>Use this link to choose a new password (valid for {minutes} minutes):</p>"
        f'<p><a href="{safe_link}">{safe_link}</a></p>'
        "<p>If you didn't request this, you can ignore this email; your password won't change.</p>"
    )
    email_service.send_email(email, "Reset your password", body)


def reset_password(db: Session, token: str, new_password: str) -> bool:
    """Consume the token and set the new password. Returns False if invalid/expired/used."""
    record = db.query(PasswordResetToken).filter(PasswordResetToken.token_hash == _hash(token)).first()
    now = datetime.now(timezone.utc)
    if record is None or record.used_at is not None or _utc(record.expires_at) <= now:
        return False

    user = db.query(User).filter(User.id == record.user_id).first()
    if user is None or not user.is_active:
        return False

    user.hashed_password = get_password_hash(new_password)
    user.password_changed_at = now
    # Burn this token and any other outstanding ones for the user
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None)
    ).update({PasswordResetToken.used_at: now})
    db.commit()
    logger.info("password_reset_completed", user_id=user.id)
    return True
