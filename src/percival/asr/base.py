"""ASR provider interfaces -- specs/audio-ingestion: ASR adapter interface
(design.md D4: provider independence so cost/quality can be tuned per
tenant without API changes).

Two shapes: `ASRProvider` (batch: one audio file in, one transcript out) and
`RealtimeASRSession` (one live streaming connection per clinical session,
used as an async context manager). Callers never construct adapters
directly: percival.asr.registry's get_asr_batch() / get_asr_realtime()
resolve the pipeline role through the model catalog (percival.aimodels) and
build the adapter registered for that profile's provider. Adapters read
their behaviour from the profile's capability fields, not from the model
name."""

from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Protocol

from fastapi import status

from percival.asr.models import TimingSource, TranscriptResult, TranscriptSegment
from percival.errors import PercivalError

OnInterim = Callable[[str, str], Awaitable[None]]  # (item_id, delta_text)
OnFinalSegment = Callable[[TranscriptSegment], Awaitable[None]]


class ASRProviderError(PercivalError):
    status_code = status.HTTP_502_BAD_GATEWAY
    code = "asr_provider_error"


class ASRTransientError(ASRProviderError):
    """Rate limiting, a timeout, a dropped connection or a provider 5xx:
    worth another attempt later (the transcription stage retries it)."""

    code = "asr_provider_unavailable"


class ASRProvider(Protocol):
    name: str

    @property
    def model(self) -> str: ...

    async def transcribe_file(
        self,
        audio: bytes,
        *,
        filename: str,
        language: str | None = None,
        locale: str | None = None,
    ) -> TranscriptResult:
        """`language` is the ISO-639-1 code passed to the provider's own
        language-detection hint (e.g. "es"). `locale` is our full session
        locale (e.g. "es-CL"), used only to select a vocabulary-boosting
        locale pack (specs/transcription) -- decoupled from `language`
        since a provider may support boosting without needing a
        country-level distinction for language detection itself."""
        ...


class RealtimeASRSession(Protocol):
    """One live transcription connection. Entering opens it; append_pcm16()
    feeds audio; final segments arrive through the on_final_segment callback
    given at construction, in turn order; exiting flushes the last turn and
    closes the connection."""

    name: str
    timing_source: TimingSource
    locale_pack_used: str | None
    locale_pack_fallback: bool

    @property
    def model(self) -> str: ...

    async def __aenter__(self) -> "RealtimeASRSession": ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...

    async def append_pcm16(self, audio: bytes) -> None: ...

    def build_result(self) -> TranscriptResult: ...
