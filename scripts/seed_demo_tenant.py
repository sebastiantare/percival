"""Dev-only convenience: create a tenant and print a fresh API key with the
scopes the demo page (web/demo.html) needs. Not for production use --
running this against a prod database would create a real, unrevoked
tenant/key. Run with the devstack up: .venv/Scripts/python.exe scripts/seed_demo_tenant.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from percival.db.session import get_session_factory  # noqa: E402
from percival.platform.auth import issue_api_key  # noqa: E402
from percival.platform.models import Tenant  # noqa: E402


async def main() -> None:
    async with get_session_factory()() as session:
        tenant = Tenant(name="demo-tenant")
        session.add(tenant)
        await session.flush()

        issued = await issue_api_key(
            session,
            tenant_id=tenant.id,
            scopes=["sessions:write", "sessions:read", "audit:read"],
        )
        await session.commit()

    print(f"tenant_id: {tenant.id}")
    print(f"api_key:   {issued.raw_key}")
    print()
    print("Paste the api_key into web/demo.html's 'API key' field.")


if __name__ == "__main__":
    asyncio.run(main())
