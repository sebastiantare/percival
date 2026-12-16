"""One-shot object-storage bootstrap: create the audio bucket and apply the
transient-audio TTL lifecycle rule. Both steps are idempotent -- the compose
`migrate` service runs this on every deploy, right after `alembic upgrade
head` (docker-compose.prod.yml).
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from percival.ingestion.storage import (  # noqa: E402
    configure_transient_lifecycle,
    ensure_bucket_exists,
)


async def main() -> None:
    await ensure_bucket_exists()
    await configure_transient_lifecycle()
    print("storage bootstrap ok: bucket exists, transient TTL lifecycle applied")


if __name__ == "__main__":
    asyncio.run(main())
