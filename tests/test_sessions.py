import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from percival.app import create_app
from percival.ingestion.models import InvalidTransitionError, Session, SessionStatus
from percival.platform.auth import issue_api_key
from percival.platform.models import Tenant


async def _make_tenant(session: AsyncSession, name: str) -> Tenant:
    tenant = Tenant(name=name)
    session.add(tenant)
    await session.flush()
    return tenant


def _new_session(tenant_id: str, status: SessionStatus = SessionStatus.CREATED) -> Session:
    return Session(
        tenant_id=tenant_id,
        professional_ref="dr-tare",
        mode="remote",
        locale="es-CL",
        status=status.value,
    )


# --- State machine (pure, no DB) -------------------------------------------


def test_created_can_go_active() -> None:
    s = _new_session("t1")
    s.transition(SessionStatus.ACTIVE)
    assert s.status == SessionStatus.ACTIVE.value


def test_created_cannot_go_completed_directly() -> None:
    s = _new_session("t1")
    with pytest.raises(InvalidTransitionError):
        s.transition(SessionStatus.COMPLETED)


def test_created_can_go_processing_directly() -> None:
    # Batch-upload path: no live "active" phase for an already-complete file.
    s = _new_session("t1")
    s.transition(SessionStatus.PROCESSING)
    assert s.status == SessionStatus.PROCESSING.value


def test_active_can_go_processing() -> None:
    s = _new_session("t1", SessionStatus.ACTIVE)
    s.transition(SessionStatus.PROCESSING)
    assert s.status == SessionStatus.PROCESSING.value


def test_processing_can_go_completed() -> None:
    s = _new_session("t1", SessionStatus.PROCESSING)
    s.transition(SessionStatus.COMPLETED)
    assert s.is_terminal


@pytest.mark.parametrize(
    "start", [SessionStatus.CREATED, SessionStatus.ACTIVE, SessionStatus.PROCESSING]
)
def test_non_terminal_states_can_be_cancelled(start: SessionStatus) -> None:
    s = _new_session("t1", start)
    s.transition(SessionStatus.CANCELLED)
    assert s.status == SessionStatus.CANCELLED.value


@pytest.mark.parametrize(
    "start", [SessionStatus.CREATED, SessionStatus.ACTIVE, SessionStatus.PROCESSING]
)
def test_non_terminal_states_can_be_failed(start: SessionStatus) -> None:
    s = _new_session("t1", start)
    s.transition(SessionStatus.FAILED)
    assert s.status == SessionStatus.FAILED.value


@pytest.mark.parametrize(
    "terminal", [SessionStatus.COMPLETED, SessionStatus.FAILED, SessionStatus.CANCELLED]
)
def test_terminal_states_accept_no_further_transitions(terminal: SessionStatus) -> None:
    s = _new_session("t1", terminal)
    for target in SessionStatus:
        with pytest.raises(InvalidTransitionError):
            s.transition(target)


def test_invalid_transition_error_carries_current_and_target() -> None:
    s = _new_session("t1")
    with pytest.raises(InvalidTransitionError) as exc_info:
        s.transition(SessionStatus.COMPLETED)
    assert exc_info.value.current == SessionStatus.CREATED
    assert exc_info.value.target == SessionStatus.COMPLETED


# --- API ---------------------------------------------------------------


@pytest.fixture
async def client() -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_app())
    return httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_create_session_requires_scope(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "session-api-noscope")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["audit:read"])
    await db_session.commit()

    resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-a", "mode": "remote"},
        headers={"Authorization": f"Bearer {issued.raw_key}"},
    )
    assert resp.status_code == 403


async def test_create_and_get_session(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "session-api-create")
    issued = await issue_api_key(
        db_session, tenant_id=tenant.id, scopes=["sessions:write", "sessions:read"]
    )
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    create_resp = await client.post(
        "/v1/sessions",
        json={
            "professional_ref": "dr-tare",
            "patient_ref": "patient-pseudo-1",
            "mode": "presential",
            "locale": "es-CL",
            "consent_attested": True,
            "consent_method": "verbal",
        },
        headers=headers,
    )
    assert create_resp.status_code == 201
    body = create_resp.json()
    assert body["status"] == "created"
    assert body["mode"] == "presential"
    assert body["consent_attested"] is True

    get_resp = await client.get(f"/v1/sessions/{body['id']}", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == body["id"]


async def test_get_session_wrong_tenant_is_404(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant_a = await _make_tenant(db_session, "session-api-cross-a")
    tenant_b = await _make_tenant(db_session, "session-api-cross-b")
    issued_a = await issue_api_key(db_session, tenant_id=tenant_a.id, scopes=["sessions:write"])
    issued_b = await issue_api_key(db_session, tenant_id=tenant_b.id, scopes=["sessions:read"])
    await db_session.commit()

    create_resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-a", "mode": "remote"},
        headers={"Authorization": f"Bearer {issued_a.raw_key}"},
    )
    session_id = create_resp.json()["id"]

    resp = await client.get(
        f"/v1/sessions/{session_id}", headers={"Authorization": f"Bearer {issued_b.raw_key}"}
    )
    assert resp.status_code == 404


async def test_cancel_session_succeeds_from_created(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "session-api-cancel")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    create_resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-a", "mode": "remote"},
        headers=headers,
    )
    session_id = create_resp.json()["id"]

    cancel_resp = await client.post(f"/v1/sessions/{session_id}/cancel", headers=headers)
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"


async def test_cancel_already_cancelled_session_is_409(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    tenant = await _make_tenant(db_session, "session-api-double-cancel")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    create_resp = await client.post(
        "/v1/sessions",
        json={"professional_ref": "dr-a", "mode": "remote"},
        headers=headers,
    )
    session_id = create_resp.json()["id"]
    await client.post(f"/v1/sessions/{session_id}/cancel", headers=headers)

    second_cancel = await client.post(f"/v1/sessions/{session_id}/cancel", headers=headers)
    assert second_cancel.status_code == 409
    assert second_cancel.json()["error"]["code"] == "conflict"
    assert second_cancel.json()["error"]["details"]["current_status"] == "cancelled"
