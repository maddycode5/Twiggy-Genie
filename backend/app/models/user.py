"""User identity, profile, preference memory, and evaluation token models."""

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, JSONType, TimestampMixin

if TYPE_CHECKING:
    from app.models.agent import Conversation, ToolLog
    from app.models.commerce import Cart, Order, OrderConfirmation

DIET_VALUES = ("veg", "jain", "eggetarian", "nonveg")
PREFERENCE_SOURCES = ("explicit", "order_history", "inferred")


class User(TimestampMixin, Base):
    """Authenticated or isolated evaluation user."""

    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, nullable=True, index=True)
    auth_provider: Mapped[str] = mapped_column(String(32), nullable=False, default="supabase")
    external_auth_id: Mapped[str | None] = mapped_column(
        String(255),
        unique=True,
        nullable=True,
        index=True,
    )
    display_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    is_eval_user: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    profile: Mapped["Profile | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    cart: Mapped["Cart | None"] = relationship(
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    confirmations: Mapped[list["OrderConfirmation"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    orders: Mapped[list["Order"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    conversations: Mapped[list["Conversation"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    preferences: Mapped[list["Preference"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    eval_tokens: Mapped[list["EvalToken"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
    )
    tool_logs: Mapped[list["ToolLog"]] = relationship(back_populates="user")


class Profile(TimestampMixin, Base):
    """User dietary profile, allergen exclusions, delivery address, and default budget."""

    __tablename__ = "profiles"
    __table_args__ = (
        CheckConstraint(
            "diet IN ('veg', 'jain', 'eggetarian', 'nonveg')",
            name="valid_diet",
        ),
        CheckConstraint("lat IS NULL OR (lat >= -90 AND lat <= 90)", name="valid_lat"),
        CheckConstraint("lng IS NULL OR (lng >= -180 AND lng <= 180)", name="valid_lng"),
        CheckConstraint(
            "default_budget IS NULL OR default_budget > 0",
            name="positive_default_budget",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    diet: Mapped[str] = mapped_column(String(20), nullable=False, default="veg")
    allergens: Mapped[list[str]] = mapped_column(JSONType, nullable=False, default=list)
    city: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    address_line: Mapped[str | None] = mapped_column(String(500), nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lng: Mapped[float | None] = mapped_column(Float, nullable=True)
    default_budget: Mapped[int | None] = mapped_column(Integer, nullable=True)

    user: Mapped["User"] = relationship(back_populates="profile")


class Preference(TimestampMixin, Base):
    """Per-user explicit or learned ordering preference."""

    __tablename__ = "preferences"
    __table_args__ = (
        UniqueConstraint("user_id", "preference_key", name="user_preference_key"),
        CheckConstraint(
            "source IN ('explicit', 'order_history', 'inferred')",
            name="valid_source",
        ),
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="valid_confidence"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    preference_key: Mapped[str] = mapped_column(String(100), nullable=False)
    preference_value: Mapped[Any] = mapped_column(JSONType, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="explicit")
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)

    user: Mapped["User"] = relationship(back_populates="preferences")


class EvalToken(Base):
    """Bearer token metadata for isolated automated evaluation users (stores SHA-256 hash only)."""

    __tablename__ = "eval_tokens"

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    token_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    profile_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        index=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    user: Mapped["User"] = relationship(back_populates="eval_tokens")
