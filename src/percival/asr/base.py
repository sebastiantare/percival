"""ASR provider interface -- specs/audio-ingestion: ASR adapter interface
(design.md D4: provider independence so cost/quality can be tuned per
tenant without API changes).

Only `transcribe_file` (batch) is defined for now. A `stream` method for
Deepgram's real-time path is deferred: no Deepgram credentials exist in
this environment yet, and designing a streaming-provider interface well
means reasoning through partial-result semantics, reconnect/resume
against a live provider connection (distinct from our own WS resume
protocol in ingestion/streaming.py), and per-word interim-vs-final
timing -- exactly the kind of design work that deserves a fresh full-
capability pass rather than a rushed guess. Revisit once Deepgram access
exists."""

from typing import Protocol

from fastapi import status

from percival.asr.models import TranscriptResult
from percival.errors import PercivalError


class ASRProviderError(PercivalError):
    status_code = status.HTTP_502_BAD_GATEWAY
    code = "asr_provider_error"


class ASRProvider(Protocol):
    name: str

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
