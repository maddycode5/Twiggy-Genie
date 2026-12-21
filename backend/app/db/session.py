"""Lazy SQLAlchemy engine and session management (Supabase PostgreSQL & SQLite ready)."""

from collections.abc import Generator
from functools import lru_cache
from urllib.parse import urlparse

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings, get_settings


def build_engine_kwargs(settings: Settings) -> tuple[str, dict[str, object]]:
    """Build SQLAlchemy URL and engine kwargs tuned for PostgreSQL/Supabase or SQLite."""
    db_url = settings.normalized_database_url
    connect_args: dict[str, object] = {}
    engine_kwargs: dict[str, object] = {"pool_pre_ping": True}

    if db_url.startswith("postgresql"):
        connect_args["connect_timeout"] = max(1, settings.db_connect_timeout_seconds)
        parsed = urlparse(db_url)
        # Supabase PgBouncer transaction pooler (port 6543) does not support prepared statements.
        if settings.db_disable_prepared_statements or parsed.port == 6543:
            connect_args["prepare_threshold"] = None
        engine_kwargs["pool_size"] = max(1, settings.db_pool_size)
        engine_kwargs["max_overflow"] = max(0, settings.db_max_overflow)
        engine_kwargs["pool_recycle"] = max(30, settings.db_pool_recycle_seconds)
    elif db_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 15

    engine_kwargs["connect_args"] = connect_args
    return db_url, engine_kwargs


@lru_cache
def get_engine() -> Engine:
    """Create and cache the SQLAlchemy engine lazily on first DB access."""
    settings = get_settings()
    db_url, engine_kwargs = build_engine_kwargs(settings)
    return create_engine(db_url, **engine_kwargs)


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    """Create and cache the SQLAlchemy sessionmaker."""
    return sessionmaker(
        bind=get_engine(),
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )


def get_db() -> Generator[Session]:
    """FastAPI dependency yielding a scoped SQLAlchemy session."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def get_db_session_factory() -> sessionmaker[Session]:
    """FastAPI dependency returning the sessionmaker (used by SSE streams to avoid pinning)."""
    return get_session_factory()


def check_database_connection() -> bool:
    """Run a lightweight connectivity check against PostgreSQL."""
    try:
        engine = get_engine()
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except (SQLAlchemyError, OSError):
        return False
