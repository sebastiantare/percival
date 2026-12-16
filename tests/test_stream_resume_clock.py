"""WP6 item 2: after a WebSocket reconnect, live-transcript timestamps
continue from the audio already accepted for the session instead of
restarting at 0 (each connection opens a fresh realtime transcriber whose
audio clock starts at 0).

The live adapter is a stand-in that, like the real bridge's teardown flush,
emits one segment per connection spanning all the audio it was given, on
its own connection-relative clock."""

import asyncio
from collections.abc import AsyncIterator
from types import TracebackType
from typing import Any

import httpx
import pytest
from httpx_ws import aconnect_ws
from httpx_ws.transport import ASGIWebSocketTransport
from sqlalchemy.ext.asyncio import AsyncSession

from percival.api.v1 import session_stream
from percival.app import create_app
from percival.asr.base import OnFinalSegment
from percival.asr.models import TimingSource, TranscriptResult, TranscriptSegment
from percival.db.session import get_session_factory
from percival.ingestion.models import SessionStatus
from percival.ingestion.streaming import encode_chunk_frame
from percival.platform.auth import issue_api_key
from percival.transcripts import finalize
from percival.transcripts.service import get_transcript_by_session, list_segments
from tests.extraction_fakes import make_session, make_tenant

# 0.1 s of pcm16 @ 24 kHz mono.
CHUNK = b"\x00\x00" * 2400


class _OneSegmentPerConnection:
    name = "clock-realtime"
    model = "clock-model"
    timing_source: TimingSource = "audio_clock"
    locale_pack_used: str | None = None
    locale_pack_fallback = False

    def __init__(self, *, on_final_segment: OnFinalSegment | None = None, **_: Any) -> None:
        self._on_final_segment = on_final_segment
        self._bytes = 0
        self._label = f"turno {len(_opened)}"
        _opened.append(self)

    async def __aenter__(self) -> "_OneSegmentPerConnection":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        if self._bytes and self._on_final_segment is not None:
            await self._on_final_segment(
                TranscriptSegment(
                    index=0,
                    text=self._label,
                    start_seconds=0.0,
                    end_seconds=self._bytes / 48000,
                    words=[],
                    confidence=None,
                    low_confidence=False,
                )
            )

    async def append_pcm16(self, audio: bytes) -> None:
        self._bytes += len(audio)

    def build_result(self) -> TranscriptResult:  # pragma: no cover -- unused by the bridge
        raise NotImplementedError


_opened: list[_OneSegmentPerConnection] = []


@pytest.fixture(scope="session")
async def ws_client() -> AsyncIterator[httpx.AsyncClient]:
    """See tests/test_session_stream.py's ws_client for why this is
    session-scoped and torn down by hand."""
    transport = ASGIWebSocketTransport(app=create_app())
    client_instance = httpx.AsyncClient(transport=transport, base_url="http://test")
    await client_instance.__aenter__()
    try:
        yield client_instance
    finally:
        try:
            await client_instance.__aexit__(None, None, None)
        except RuntimeError as exc:
            if "different task" not in str(exc):
                raise


async def _send(
    ws_client: httpx.AsyncClient,
    session_id: str,
    headers: dict[str, str],
    seqs: list[int],
    *,
    end: bool,
) -> dict[str, Any]:
    url = f"ws://test/v1/sessions/{session_id}/stream"
    async with aconnect_ws(url, ws_client, headers=headers) as ws:
        await ws.send_json({"type": "start", "codec": "pcm16", "sample_rate": 24000})
        started: dict[str, Any] = await ws.receive_json()
        for seq in seqs:
            await ws.send_bytes(encode_chunk_frame(seq, CHUNK))

        async def until_done() -> None:
            acked: set[int] = set()
            while True:
                message = await ws.receive_json()
                if message.get("type") == "ack":
                    acked.add(message["seq"])
                    if acked >= set(seqs):
                        if not end:
                            return
                        await ws.send_json({"type": "end"})
                if message.get("type") == "state" and message.get("status") in (
                    "completed",
                    "failed",
                ):
                    return

        await asyncio.wait_for(until_done(), timeout=20)
    return started


async def _segments(tenant_id: str, session_id: str) -> list[tuple[str, float, float]]:
    async with get_session_factory()() as db:
        transcript = await get_transcript_by_session(db, tenant_id=tenant_id, session_id=session_id)
        if transcript is None:
            return []
        rows = await list_segments(db, tenant_id=tenant_id, transcript_id=transcript.id)
        return [(r.text, r.start_seconds, r.end_seconds) for r in rows]


async def _wait_for_segments(tenant_id: str, session_id: str, count: int) -> None:
    for _ in range(200):
        if len(await _segments(tenant_id, session_id)) >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"expected {count} segment(s)")


async def test_timestamps_after_a_reconnect_continue_from_the_accepted_audio(
    db_session: AsyncSession, ws_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_extraction(*_: Any, **__: Any) -> str:
        return "extract:none"

    _opened.clear()
    monkeypatch.setattr(finalize, "enqueue_extraction", no_extraction)
    monkeypatch.setattr(session_stream, "realtime_asr_available", lambda codec, rate: True)
    monkeypatch.setattr(
        session_stream, "get_asr_realtime", lambda **kw: _OneSegmentPerConnection(**kw)
    )
    tenant = await make_tenant(db_session, "resume-clock")
    issued = await issue_api_key(db_session, tenant_id=tenant.id, scopes=["sessions:write"])
    clinical_session = await make_session(db_session, tenant.id, status=SessionStatus.CREATED)
    await db_session.commit()
    headers = {"Authorization": f"Bearer {issued.raw_key}"}

    # Connection 1: 0.3 s of audio, then the network drops (no `end`).
    await _send(ws_client, clinical_session.id, headers, [0, 1, 2], end=False)
    await _wait_for_segments(tenant.id, clinical_session.id, 1)

    # Connection 2: resends the last chunk (a duplicate, not transcribed
    # again), then 0.2 s of new audio, then `end`.
    started = await _send(ws_client, clinical_session.id, headers, [2, 3, 4], end=True)

    assert started["resumed_from"] == 2
    segments = await _segments(tenant.id, clinical_session.id)
    assert [(text, round(s, 3), round(e, 3)) for text, s, e in segments] == [
        ("turno 0", 0.0, 0.3),
        ("turno 1", 0.3, 0.5),
    ]
    async with get_session_factory()() as db:
        transcript = await get_transcript_by_session(
            db, tenant_id=tenant.id, session_id=clinical_session.id
        )
        assert transcript is not None
        assert round(transcript.duration_seconds or 0, 3) == 0.5
