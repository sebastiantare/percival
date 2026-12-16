"""ASR provider registry -- docs/plan 2026-11-22 section 3.3 rule 2:
get_asr_batch() and get_asr_realtime() are the only ways pipeline code
obtains an ASR adapter. They resolve the role through the model catalog
(percival.aimodels) and build the adapter registered here for the
profile's provider, handing it the profile.

Adding a provider (say Deepgram) is one adapter class per mode plus one
entry in each table below and in aimodels.schema.ASR_PROVIDER_MODES; the
catalog then points roles at its profiles. tests/test_aimodels_catalog.py
checks this table and ASR_PROVIDER_MODES agree.

Missing API keys fail at first use (adapter construction), not at import,
so the API can boot without every provider's key.
"""

from collections.abc import Callable
from dataclasses import dataclass

from percival.aimodels import ASRProfile, ModelCatalogError, resolve_asr
from percival.asr import fake_provider, openai_realtime
from percival.asr.base import ASRProvider, OnFinalSegment, OnInterim, RealtimeASRSession
from percival.asr.openai_provider import OpenAIBatchASRProvider
from percival.config import get_settings

# Why a stream is not live-transcribed (realtime_unavailable_reason): the
# error codes a client sees in the `started` message, the session.failed
# webhook and the audit log.
STREAM_FORMAT_UNSUPPORTED = "stream_format_unsupported"
REALTIME_UNAVAILABLE = "realtime_unavailable"


def _openai_key_configured() -> bool:
    return bool(get_settings().openai_api_key)


@dataclass(frozen=True)
class BatchAdapter:
    create: Callable[[ASRProfile], ASRProvider]
    credentials_configured: Callable[[], bool]


@dataclass(frozen=True)
class RealtimeAdapter:
    create: Callable[..., RealtimeASRSession]
    # Which client stream formats this adapter can bridge live.
    accepts_stream: Callable[[str | None, int | None], bool]
    credentials_configured: Callable[[], bool]


BATCH_ADAPTERS: dict[str, BatchAdapter] = {
    "openai": BatchAdapter(
        create=lambda profile: OpenAIBatchASRProvider(profile=profile),
        credentials_configured=_openai_key_configured,
    ),
    # Development and tests only (scripted output; refused in production by
    # the catalog before it gets here).
    "fake": BatchAdapter(
        create=lambda profile: fake_provider.FakeBatchASRProvider(profile=profile),
        credentials_configured=lambda: True,
    ),
}

REALTIME_ADAPTERS: dict[str, RealtimeAdapter] = {
    "openai": RealtimeAdapter(
        create=openai_realtime.OpenAIRealtimeTranscriber,
        accepts_stream=openai_realtime.is_realtime_eligible,
        credentials_configured=_openai_key_configured,
    ),
    "fake": RealtimeAdapter(
        create=fake_provider.FakeRealtimeTranscriber,
        accepts_stream=fake_provider.accepts_stream,
        credentials_configured=lambda: True,
    ),
}


def _batch_adapter(profile: ASRProfile) -> BatchAdapter:
    adapter = BATCH_ADAPTERS.get(profile.provider)
    if adapter is None:
        raise ModelCatalogError(
            f"No batch ASR adapter is registered for provider {profile.provider!r} "
            f"(profile {profile.key!r})."
        )
    return adapter


def _realtime_adapter(profile: ASRProfile) -> RealtimeAdapter:
    adapter = REALTIME_ADAPTERS.get(profile.provider)
    if adapter is None:
        raise ModelCatalogError(
            f"No realtime ASR adapter is registered for provider {profile.provider!r} "
            f"(profile {profile.key!r})."
        )
    return adapter


def get_asr_batch() -> ASRProvider:
    """The adapter for role asr.batch (upload -> transcript job)."""
    profile = resolve_asr("asr.batch")
    return _batch_adapter(profile).create(profile)


def get_asr_realtime(
    *,
    language: str | None = None,
    locale: str | None = None,
    on_interim: OnInterim | None = None,
    on_final_segment: OnFinalSegment | None = None,
) -> RealtimeASRSession:
    """A not-yet-entered live session for role asr.realtime (WebSocket
    bridge). Use it as an async context manager."""
    profile = resolve_asr("asr.realtime")
    return _realtime_adapter(profile).create(
        profile=profile,
        language=language,
        locale=locale,
        on_interim=on_interim,
        on_final_segment=on_final_segment,
    )


def realtime_unavailable_reason(codec: str | None, sample_rate: int | None) -> str | None:
    """None when a stream in this format can be live-transcribed right now;
    otherwise why not: STREAM_FORMAT_UNSUPPORTED (the asr.realtime adapter
    does not take this codec/sample rate) or REALTIME_UNAVAILABLE (its
    provider credentials are not configured). A stream that is not
    live-transcribed is still stored, but its session ends `failed` with
    that code (see api/v1/session_stream.py)."""
    adapter = _realtime_adapter(resolve_asr("asr.realtime"))
    if not adapter.accepts_stream(codec, sample_rate):
        return STREAM_FORMAT_UNSUPPORTED
    if not adapter.credentials_configured():
        return REALTIME_UNAVAILABLE
    return None


def realtime_asr_available(codec: str | None, sample_rate: int | None) -> bool:
    """Whether a stream in this format can be live-transcribed right now
    (realtime_unavailable_reason() says why not)."""
    return realtime_unavailable_reason(codec, sample_rate) is None
