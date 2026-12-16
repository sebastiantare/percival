"""OpenAI ASR provider tests.

The pure-logic tests (segment/word mapping, fail-fast on missing key) run
unconditionally. test_transcribe_file_against_real_openai_api hits the
real OpenAI API with a synthesized Spanish fixture and is skipped when
OPENAI_API_KEY isn't set -- no mocking the provider, but also no burning
paid-API credit on every CI run for a third-party service (unlike our own
Postgres/Redis/MinIO, which we always run for real, this is a paid
external dependency)."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from percival.asr.base import ASRProviderError
from percival.asr.openai_provider import OpenAIBatchASRProvider, _to_segment
from percival.config import get_settings

_FIXTURE = Path(__file__).parent / "fixtures" / "es_sample_consultation.wav"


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


@pytest.mark.live
@pytest.mark.skipif(not get_settings().openai_api_key, reason="requires OPENAI_API_KEY")
async def test_transcribe_file_against_real_openai_api() -> None:
    provider = OpenAIBatchASRProvider()
    audio = _FIXTURE.read_bytes()

    result = await provider.transcribe_file(audio, filename="consultation.wav", language="es")

    assert "abdominal" in result.text.lower()
    assert "ibuprofeno" in result.text.lower()
    assert result.provider == "openai"
    assert len(result.segments) >= 1
    assert all(seg.words for seg in result.segments)
