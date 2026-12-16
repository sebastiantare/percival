"""Create a tenant and issue its first API key (production-appropriate
counterpart to seed_demo_tenant.py). The raw key is printed exactly once --
only its salted hash is stored.

Run inside the app container against the prod stack:
    docker compose -f docker-compose.prod.yml --env-file .env.prod \
        run --rm app python scripts/create_tenant.py --name "clinica-x"

Or locally against the devstack:
    .venv/Scripts/python.exe scripts/create_tenant.py --name "test-tenant"

--consent-required makes the tenant `consent_required` (specs/compliance-
security: Patient-consent tracking): audio is then refused for any of its
sessions without a consent attestation. Off by default.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from percival.db.session import get_session_factory  # noqa: E402
from percival.platform.auth import IssuedApiKey, issue_api_key  # noqa: E402
from percival.platform.models import Tenant  # noqa: E402

DEFAULT_SCOPES = (
    "sessions:write,sessions:read,templates:write,webhooks:manage,webhooks:read,audit:read,"
    "usage:read"
)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True, help="Tenant display name (e.g. the clinic).")
    parser.add_argument(
        "--scopes",
        default=DEFAULT_SCOPES,
        help=f"Comma-separated scopes for the issued key (default: {DEFAULT_SCOPES}).",
    )
    parser.add_argument(
        "--consent-required",
        action="store_true",
        help="Refuse audio for sessions without a patient-consent attestation (default: off).",
    )
    return parser.parse_args(argv)


async def create_tenant(
    *, name: str, scopes: list[str], consent_required: bool = False
) -> tuple[Tenant, IssuedApiKey]:
    async with get_session_factory()() as session:
        tenant = Tenant(name=name, consent_required=consent_required)
        session.add(tenant)
        await session.flush()
        issued = await issue_api_key(session, tenant_id=tenant.id, scopes=scopes)
        await session.commit()
    return tenant, issued


async def main() -> None:
    args = parse_args()
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]

    tenant, issued = await create_tenant(
        name=args.name, scopes=scopes, consent_required=args.consent_required
    )

    print(f"tenant_id: {tenant.id}")
    print(f"scopes:    {', '.join(scopes)}")
    print(f"consent_required: {str(tenant.consent_required).lower()}")
    print(f"api_key:   {issued.raw_key}")
    print()
    print("Store the api_key now -- it cannot be recovered later.")


if __name__ == "__main__":
    asyncio.run(main())
