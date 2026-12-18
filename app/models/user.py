from sqlalchemy import Column, Integer, String, Boolean, DateTime
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.core.database import Base


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    username = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    is_active = Column(Boolean, default=True)
    is_superuser = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    # Tokens issued before this moment are rejected (set on password change/reset)
    password_changed_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    accounts = relationship("Account", back_populates="user", cascade="all, delete-orphan", foreign_keys="[Account.user_id]")
    simplefin_connection = relationship("SimpleFINConnection", back_populates="user", uselist=False, cascade="all, delete-orphan")
    transactions = relationship("Transaction", back_populates="user", cascade="all, delete-orphan")
    categories = relationship("Category", back_populates="user", cascade="all, delete-orphan")
    import_sessions = relationship("ImportSession", back_populates="user", cascade="all, delete-orphan")
    category_rules = relationship("CategoryRule", back_populates="user", cascade="all, delete-orphan")
    parser_templates = relationship("BankParserTemplate", back_populates="user", cascade="all, delete-orphan")
    settings = relationship("UserSettings", back_populates="user", uselist=False, cascade="all, delete-orphan")
    savings_goals = relationship("SavingsGoal", back_populates="user", cascade="all, delete-orphan")
    household_memberships = relationship(
        "HouseholdMember", back_populates="user", cascade="all, delete-orphan"
    )
    sent_invitations = relationship(
        "HouseholdInvitation",
        foreign_keys="[HouseholdInvitation.inviter_user_id]",
        back_populates="inviter",
        cascade="all, delete-orphan",
    )
    received_invitations = relationship(
        "HouseholdInvitation",
        foreign_keys="[HouseholdInvitation.invitee_user_id]",
        back_populates="invitee",
        cascade="all, delete-orphan",
    )
