"""Alembic migration environment wired to Twiggy Genie settings and Base metadata."""

from logging.config import fileConfig
from urllib.parse import urlparse

from alembic import context
from sqlalchemy import engine_from_config, pool

import app.models  # noqa: F401  # Registers all 15 ORM models on Base.metadata
from app.core.config import get_settings, normalize_database_url
from app.db.base import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Allow tests or CLI `-x sqlalchemy.url=...` to override the default URL.
raw_ini_url = config.get_main_option("sqlalchemy.url") or ""
if not raw_ini_url or raw_ini_url == (
    "postgresql+psycopg://twiggy:change_me_local_only@localhost:5432/twiggy_genie"
):
    effective_url = get_settings().normalized_database_url
else:
    effective_url = normalize_database_url(raw_ini_url)

# Escape `%` so ConfigParser interpolation never fails on URL-encoded passwords.
config.set_main_option("sqlalchemy.url", effective_url.replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    connect_args: dict[str, object] = {}
    parsed = urlparse(effective_url)
    if effective_url.startswith("postgresql") and parsed.port == 6543:
        connect_args["prepare_threshold"] = None

    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
