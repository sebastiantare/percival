"""CI-only Postgres bootstrap.

The official postgres Docker image's POSTGRES_USER is created as superuser
by default, which would silently make every RLS policy a no-op in CI (see
design.md D6 -- the exact gotcha hit locally in task 1.5, where the dev role
was initially created SUPERUSER for convenience). Mirrors what
scripts/devstack.ps1 does for local dev: demote to an ordinary role, then
grant schema privileges explicitly since ownership doesn't imply schema
access on modern Postgres.
"""

import asyncio
import os

import asyncpg


async def main() -> None:
    dsn = os.environ["PERCIVAL_CI_ADMIN_DSN"]
    app_role = os.environ.get("PERCIVAL_DB_ROLE", "percival")

    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(f"ALTER ROLE {app_role} NOSUPERUSER")
        await conn.execute(f"GRANT ALL ON SCHEMA public TO {app_role}")
    finally:
        await conn.close()
    print(f"Demoted role '{app_role}' to NOSUPERUSER and granted schema privileges.")


if __name__ == "__main__":
    asyncio.run(main())
