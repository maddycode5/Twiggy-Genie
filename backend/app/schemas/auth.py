"""Pydantic schemas for authentication, user profiles, and evaluation tokens."""

import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DietType = Literal["veg", "jain", "eggetarian", "nonveg"]

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalise_allergens(value: list[str]) -> list[str]:
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in value:
        normalised = item.strip().lower()
        if normalised and normalised not in seen:
            seen.add(normalised)
            cleaned.append(normalised)
    return cleaned


def _validate_email(value: str) -> str:
    cleaned = value.strip().lower()
    if not _EMAIL_RE.match(cleaned) or len(cleaned) > 320:
        raise ValueError("Invalid email address.")
    return cleaned


class ProfileResponse(BaseModel):
    """Public profile representation returned to the owning user."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    diet: DietType
    allergens: list[str]
    city: str
    address_line: str | None
    lat: float | None
    lng: float | None
    default_budget: int | None


class UserResponse(BaseModel):
    """Public user representation returned to the owning user."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str | None
    display_name: str | None
    auth_provider: str
    is_eval_user: bool


class SignupRequest(BaseModel):
    """Signup payload forwarded to Supabase Auth with optional initial profile fields."""

    model_config = ConfigDict(extra="forbid")

    email: str
    password: str = Field(min_length=8, max_length=128)
    display_name: str | None = Field(default=None, max_length=120)
    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(default="Bengaluru", min_length=1, max_length=64)
    address_line: str | None = Field(default=None, max_length=500)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    default_budget: int | None = Field(default=None, gt=0)

    _check_email = field_validator("email")(_validate_email)
    _check_allergens = field_validator("allergens")(_normalise_allergens)

    @model_validator(mode="after")
    def _validate_coords_pair(self) -> "SignupRequest":
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both lat and lng must be provided together.")
        return self


class LoginRequest(BaseModel):
    """Email/password login payload verified through Supabase Auth."""

    model_config = ConfigDict(extra="forbid")

    email: str
    password: str = Field(min_length=1, max_length=128)

    _check_email = field_validator("email")(_validate_email)


class AuthResponse(BaseModel):
    """Response returned after signup or login."""

    access_token: str | None = None
    refresh_token: str | None = None
    token_type: Literal["bearer"] = "bearer"
    expires_in: int | None = None
    requires_email_confirmation: bool = False
    message: str | None = None
    user: UserResponse | None = None
    profile: ProfileResponse | None = None


class MeResponse(BaseModel):
    """Current authenticated identity and profile."""

    user: UserResponse
    profile: ProfileResponse | None = None
    auth_method: Literal["eval_token", "supabase_jwt"]


class ProfileUpdateRequest(BaseModel):
    """Authenticated user's profile update payload."""

    model_config = ConfigDict(extra="forbid")

    diet: DietType | None = None
    allergens: list[str] | None = None
    city: str | None = Field(default=None, min_length=1, max_length=64)
    address_line: str | None = Field(default=None, max_length=500)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    default_budget: int | None = Field(default=None, gt=0)

    @field_validator("allergens")
    @classmethod
    def _check_allergens(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _normalise_allergens(value)

    @model_validator(mode="after")
    def _validate_coords_pair(self) -> "ProfileUpdateRequest":
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both lat and lng must be provided together.")
        return self


class EvalTokenRequest(BaseModel):
    """Request contract for POST /api/eval/token."""

    model_config = ConfigDict(extra="forbid")

    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = Field(default="Bengaluru", min_length=1, max_length=64)
    budget: int | None = Field(default=None, gt=0)
    address_line: str | None = Field(default=None, max_length=500)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)

    _check_allergens = field_validator("allergens")(_normalise_allergens)

    @model_validator(mode="after")
    def _validate_coords_pair(self) -> "EvalTokenRequest":
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Both lat and lng must be provided together.")
        return self


class EvalTokenResponse(BaseModel):
    """Exact response contract for POST /api/eval/token: {"token": "..."}."""

    token: str
