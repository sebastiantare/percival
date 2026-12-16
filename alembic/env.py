import asyncio
from logging.config import fileConfig

from alembic import context

from percival.compliance import models as compliance_models  # noqa: F401
from percival.config import get_settings
from percival.db.base import Base
from percival.db.session import get_engine
from percival.extraction import models as extraction_models  # noqa: F401
from percival.ingestion import models as ingestion_models  # noqa: F401
from percival.notes import models as note_models  # noqa: F401
from percival.platform import models as platform_models  # noqa: F401
from percival.platform import webhook_models  # noqa: F401
from percival.templates import models as template_models  # noqa: F401
from percival.transcripts import models as transcript_models  # noqa: F401

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = get_engine()
    async with engine.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
