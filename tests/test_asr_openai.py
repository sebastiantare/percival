"""OpenAI ASR provider tests.

Deliberately NOT hitting the real OpenAI API here: the configured
OPENAI_API_KEY authenticates fine (client.models.list() succeeds) but the
account has no billing/credits, so paid endpoints (audio.speech,
audio.transcriptions) return `insufficient_quota`. See the task 2.6
handoff note -- once credits are added, add a live test alongside these
using tests/fixtures (none checked in yet, since generating one requires
the same paid TTS endpoint that's currently quota-blocked).

These tests cover what's independently verifiable right now: the
segment/word mapping logic (_to_segment) against realistic
SDK-shaped objects, and the fail-fast behavior when no API key is
configured."""

from types import SimpleNamespace

import pytest

from percival.asr.base import ASRProviderError
from percival.asr.openai_provider import OpenAIBatchASRProvider, _to_segment


def test_missing_api_key_raises_immediately() -> None:
    with pytest.raises(ASRProviderError):
        OpenAIBatchASRProvider(api_key="")


def test_to_segment_maps_words_within_segment_bounds() -> None:
    segment = SimpleNamespace(
        text=" hola mundo ", start=0.0, end=1.0, avg_logprob=-0.2
    )
    words = [
        SimpleNamespace(word="hola", start=0.0, end=0.4),
        SimpleNamespace(word="mundo", start=0.4, end=0.9),
        SimpleNamespace(word="fuera", start=1.5, end=1.9),  # different segment
    ]

    result = _to_segment(0, segment, words)

    assert result.text == "hola mundo"
    assert [w.text for w in result.words] == ["hola", "mundo"]
    assert result.low_confidence is False
    assert result.confidence is not None


def test_to_segment_flags_low_confidence_below_threshold() -> None:
    segment = SimpleNamespace(text="ruido", start=0.0, end=1.0, avg_logprob=-2.5)

    result = _to_segment(0, segment, [])

    assert result.low_confidence is True


def test_to_segment_handles_missing_avg_logprob() -> None:
    segment = SimpleNamespace(text="sin confianza", start=0.0, end=1.0)

    result = _to_segment(0, segment, [])

    assert result.confidence is None
    assert result.low_confidence is False
