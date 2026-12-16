"""Consent enforcement -- specs/compliance-security: Patient-consent
tracking (OpenSpec task 6.1).

A tenant flagged `consent_required` (tenants.consent_required, set with
scripts/create_tenant.py --consent-required; off by default) gets no audio
processed for a session without a consent attestation: the batch upload
answers 409 `consent_required` and the stream handshake an error
`consent_required` with close code 4005, both before any audio is stored or
the session changes state. The attestation is given at session creation
(consent_attested) or afterwards with POST /v1/sessions/{id}/consent.

Audit (consent changes and refusals; ids, the method and the entry point
only): `session.consent_attested` {"method"} and `session.consent_missing`
{"via": "upload" | "stream"}.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from percival.compliance.audit import record_event
from percival.errors import ConflictError
from percival.platform.models import Tenant

CONSENT_REQUIRED = "consent_required"
CONSENT_ATTESTED_ACTION = "session.consent_attested"
CONSENT_MISSING_ACTION = "session.consent_missing"
CONSENT_REQUIRED_MESSAGE = (
    "This tenant requires a patient-consent attestation before audio is processed. Attest it "
    "with POST /v1/sessions/{id}/consent (or consent_attested at creation), then retry."
)


class ConsentRequiredError(ConflictError):
    code = CONSENT_REQUIRED


async def consent_missing(db: AsyncSession, *, tenant_id: str, attested: bool) -> bool:
    """True when the tenant is consent_required and the session (whose
    consent_attested is `attested`) carries no attestation. No query when
    the session is attested."""
    if attested:
        return False
    required = await db.scalar(select(Tenant.consent_required).where(Tenant.id == tenant_id))
    return bool(required)


async def record_consent_missing(
    db: AsyncSession, *, tenant_id: str, actor_id: str, session_id: str, via: str
) -> None:
    """Audits a refused attempt to send audio (flushes; the caller commits)."""
    await record_event(
        db,
        tenant_id=tenant_id,
        action=CONSENT_MISSING_ACTION,
        actor_id=actor_id,
        resource_type="session",
        resource_id=session_id,
        details={"via": via},
    )


async def record_consent_attested(
    db: AsyncSession, *, tenant_id: str, actor_id: str, session_id: str, method: str | None
) -> None:
    """Audits an attestation (flushes; the caller commits). `method` is the
    client's label for how consent was obtained (e.g. "verbal")."""
    await record_event(
        db,
        tenant_id=tenant_id,
        action=CONSENT_ATTESTED_ACTION,
        actor_id=actor_id,
        resource_type="session",
        resource_id=session_id,
        details={"method": method},
    )
