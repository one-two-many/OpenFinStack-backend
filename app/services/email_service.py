"""Outbound email via the Alfred mail service (POST {ALFRED_URL}/send-email).

Optional: when ALFRED_URL is unset nothing is sent and callers fall back to logging.
"""
import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


def email_configured() -> bool:
    return bool(settings.ALFRED_URL and settings.ALFRED_API_KEY)


def send_email(to: str, subject: str, html: str) -> bool:
    """Send an HTML email through Alfred. Returns False (logging only the error type) on failure."""
    try:
        response = httpx.post(
            f"{settings.ALFRED_URL.rstrip('/')}/send-email",
            headers={"x-api-key": settings.ALFRED_API_KEY},
            json={"to": to, "subject": subject, "html": html},
            timeout=10,
        )
        response.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 - never leak URLs/keys from the exception
        logger.error("email_send_failed", error_type=type(exc).__name__)
        return False
