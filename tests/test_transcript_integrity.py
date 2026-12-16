"""Transcript integrity under reconnects and long sessions
(transcripts/service.py; WP4a item 5), against the real Postgres.

- reads are deterministic: the latest transcript of a session wins;
- create-or-get is safe when two connections of one session create at
  once (a Postgres advisory lock keyed on the session);
- appending a segment costs the same number of statements whether the
  transcript has 1 segment or 100 (it used to re-list them all), and two
  appenders cannot take the same index.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from percival.asr.models import TranscriptSegment
from percival.db.repository import TenantScopedRepository
from percival.db.session import get_engine, get_session_factory
from percival.ingestion.models import SessionStatus
from percival.transcripts.models import Transcript
from percival.transcripts.service import (
    append_segment,
    get_or_create_transcript,
    get_transcript_by_session,
    list_segments,
    persist_transcript,
)
from tests.extraction_fakes import make_session, make_tenant, transcript_result


async def _session(db: AsyncSession, name: str) -> tuple[str, str]:
    tenant = await make_tenant(db, name)
    clinical_session = await make_session(db, tenant.id, status=SessionStatus.ACTIVE)
    await db.commit()
    return tenant.id, clinical_session.id


def _segment(text: str, start: float) -> TranscriptSegment:
    return TranscriptSegment(
        index=-1,
        text=text,
        start_seconds=start,
        end_seconds=start + 1.0,
        words=[],
        confidence=None,
        low_confidence=False,
    )


async def _realtime_transcript(db: AsyncSession, tenant_id: str, session_id: str) -> Transcript:
    return await get_or_create_transcript(
        db,
        tenant_id=tenant_id,
        session_id=session_id,
        provider="fake-realtime",
        model="fake-realtime-model",
    )


@contextmanager
def _count_statements() -> Iterator[list[str]]:
    statements: list[str] = []

    def before(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    sync_engine = get_engine().sync_engine
    event.listen(sync_engine, "before_cursor_execute", before)
    try:
        yield statements
    finally:
        event.remove(sync_engine, "before_cursor_execute", before)


async def test_the_latest_transcript_of_a_session_is_the_one_read(db_session: AsyncSession) -> None:
    """Re-transcription adds a row (no uniqueness on session_id); reading
    used to take whichever row the database returned first."""
    tenant_id, session_id = await _session(db_session, "integrity-latest")
    first = await persist_transcript(
        db_session, tenant_id=tenant_id, session_id=session_id, result=transcript_result(["uno"])
    )
    await db_session.commit()
    second = await persist_transcript(
        db_session, tenant_id=tenant_id, session_id=session_id, result=transcript_result(["dos"])
    )
    await db_session.commit()
    assert first.id != second.id

    for _ in range(3):
        async with get_session_factory()() as db:
            latest = await get_transcript_by_session(db, tenant_id=tenant_id, session_id=session_id)
        assert latest is not None and latest.id == second.id


async def test_concurrent_creators_share_one_transcript(db_session: AsyncSession) -> None:
    """Two connections of one session (an overlapping reconnect) finalize
    their first segment at the same moment: one transcript, not two."""
    tenant_id, session_id = await _session(db_session, "integrity-concurrent")
    factory = get_session_factory()

    async with factory() as first_db, factory() as second_db:
        created = await _realtime_transcript(first_db, tenant_id, session_id)  # holds the lock
        second_task = asyncio.create_task(_realtime_transcript(second_db, tenant_id, session_id))
        await asyncio.sleep(0.3)
        # The second creator waits on the session lock instead of inserting.
        assert not second_task.done()
        await first_db.commit()
        found = await asyncio.wait_for(second_task, timeout=10)
        await second_db.commit()

    assert found.id == created.id
    async with factory() as db:
        repo = await TenantScopedRepository.create(db, tenant_id, Transcript)
        rows = await repo.list(where=Transcript.session_id == session_id)
    assert [row.id for row in rows] == [created.id]


async def test_append_is_constant_in_statements(db_session: AsyncSession) -> None:
    tenant_id, session_id = await _session(db_session, "integrity-append-cost")
    transcript = await _realtime_transcript(db_session, tenant_id, session_id)
    await db_session.commit()

    async def append_and_capture(index: int) -> list[str]:
        with _count_statements() as statements:
            await append_segment(
                db_session,
                tenant_id=tenant_id,
                transcript=transcript,
                segment=_segment(f"frase {index}", float(index)),
            )
        await db_session.commit()
        return statements

    first = await append_and_capture(0)
    for i in range(1, 60):
        await append_segment(
            db_session,
            tenant_id=tenant_id,
            transcript=transcript,
            segment=_segment(f"frase {i}", float(i)),
        )
    await db_session.commit()
    later = await append_and_capture(60)

    assert len(later) == len(first)
    # What the old code really paid for: each append selected every earlier
    # segment row (re-listing the transcript). Now it reads one aggregate.
    selects = [s for s in later if s.lstrip().upper().startswith("SELECT")]
    assert [s for s in selects if "transcript_segments.text" in s] == []
    assert any("max(transcript_segments.index)" in s for s in later)

    rows = await list_segments(db_session, tenant_id=tenant_id, transcript_id=transcript.id)
    assert [row.index for row in rows] == list(range(61))
    assert transcript.text.startswith("frase 0 frase 1 ") and transcript.text.endswith("frase 60")


async def test_concurrent_appenders_never_share_an_index(db_session: AsyncSession) -> None:
    tenant_id, session_id = await _session(db_session, "integrity-append-race")
    transcript = await _realtime_transcript(db_session, tenant_id, session_id)
    await db_session.commit()
    factory = get_session_factory()

    async def append_from_a_connection(text: str, start: float) -> None:
        async with factory() as db:
            own = await _realtime_transcript(db, tenant_id, session_id)
            await append_segment(
                db, tenant_id=tenant_id, transcript=own, segment=_segment(text, start)
            )
            await db.commit()

    await asyncio.gather(*(append_from_a_connection(f"parte {i}", float(i)) for i in range(8)))

    async with factory() as db:
        rows = await list_segments(db, tenant_id=tenant_id, transcript_id=transcript.id)
        latest = await get_transcript_by_session(db, tenant_id=tenant_id, session_id=session_id)
    assert sorted(row.index for row in rows) == list(range(8))
    # The running text kept every part (no lost update between appenders).
    assert latest is not None
    assert sorted(latest.text.replace("parte ", "").split()) == [str(i) for i in range(8)]
