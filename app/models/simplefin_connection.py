import base64
import hashlib
from typing import Optional

from cryptography.fernet import Fernet
from sqlalchemy import Column, Integer, String, DateTime, ForeignKey
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.core.config import settings
from app.core.database import Base


def _cipher() -> Fernet:
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.SECRET_KEY.encode()).digest())
    return Fernet(key)


class SimpleFINConnection(Base):
    """
    A user's SimpleFIN Bridge connection.

    The access URL embeds Basic Auth credentials, so it is encrypted at rest with Fernet
    (key derived from SECRET_KEY, same scheme as UserSettings).
    """
    __tablename__ = "simplefin_connections"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    _access_url = Column("access_url", String(1000), nullable=False)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(String(500), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    user = relationship("User", back_populates="simplefin_connection")

    @property
    def access_url(self) -> Optional[str]:
        if not self._access_url:
            return None
        try:
            return _cipher().decrypt(self._access_url.encode()).decode()
        except Exception:
            return None

    @access_url.setter
    def access_url(self, value: str):
        self._access_url = _cipher().encrypt(value.encode()).decode()
