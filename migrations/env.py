from alembic import context
from sqlalchemy import create_engine, pool

from pdfsum.config import get_settings
from pdfsum.db.engine import to_psycopg_url

# Schema tables arrive in Task 1.1; autogenerate will use their metadata then.
target_metadata = None


def _url() -> str:
    # An URL set by the caller (the test fixture) wins over settings.
    override = context.config.attributes.get("url")
    if override:
        return to_psycopg_url(str(override))
    return to_psycopg_url(get_settings().database_url.get_secret_value())


def run_migrations_offline() -> None:
    context.configure(url=_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
