"""Centralised ownership guards reused across user-scoped API and MCP resources."""

from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import Select, select
from sqlalchemy.orm import Session


def assert_owner(
    owner_user_id: UUID,
    current_user_id: UUID,
    resource_name: str = "resource",
) -> None:
    """Raise HTTP 403 when an authenticated user attempts to access another user's resource."""
    if owner_user_id != current_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"You do not have permission to access this {resource_name}.",
        )


def scope_query_to_user(stmt: Select[Any], model: Any, current_user_id: UUID) -> Select[Any]:
    """Append a mandatory user_id ownership filter to a SQLAlchemy select statement."""
    return stmt.where(model.user_id == current_user_id)


def get_owned_or_403[ModelT](
    db: Session,
    model: type[ModelT],
    resource_id: Any,
    current_user_id: UUID,
    resource_name: str = "resource",
) -> ModelT:
    """Fetch a resource by primary key, returning 404 if missing or 403 if owned by another user."""
    instance = db.get(model, resource_id)
    if instance is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{resource_name.capitalize()} not found.",
        )
    assert_owner(instance.user_id, current_user_id, resource_name=resource_name)  # type: ignore[attr-defined]
    return instance


def get_owned_or_404[ModelT](
    db: Session,
    model: type[ModelT],
    resource_id: Any,
    current_user_id: UUID,
    resource_name: str = "resource",
) -> ModelT:
    """Fetch a resource scoped strictly to current_user_id, avoiding cross-user existence leaks."""
    stmt = scope_query_to_user(
        select(model).where(model.id == resource_id),  # type: ignore[attr-defined]
        model,
        current_user_id,
    )
    instance = db.scalars(stmt).first()
    if instance is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{resource_name.capitalize()} not found.",
        )
    return instance
