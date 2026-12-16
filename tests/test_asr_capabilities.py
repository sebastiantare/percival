"""ASR adapters branch on profile capabilities, never on the model name
(plan 2026-11-22 section 3.3 rule 3). Profiles come from the packaged
catalog, varied with model_copy() to reach each branch. Mocked OpenAI
client, no network."""

import io
import wave
from datetime import date
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from openai import RateLimitError, omit

from percival.aimodels import ASRProfile, load_catalog
from percival.asr.base import ASRProviderError
from percival.asr.models import TranscriptSegment
from percival.asr.openai_provider import OpenAIBatchASRProvider
from percival.asr.openai_realtime import OpenAIRealtimeTranscriber, build_realtime_session_config
from percival.config import Settings
from percival.locale.packs import (
    build_boost_instruction,
    build_boost_keywords,
    build_boost_prompt,
    load_locale_pack,
)
from tests.openai_fakes import install_fake_batch_client, install_fake_realtime, verbose_response

PACK = load_locale_pack("es-CL").pack


def _profile(key: str, **changes: Any) -> ASRProfile:
    catalog = load_catalog(Settings(), today=date(2026, 11, 22))
    profile = catalog.asr[key]
    return profile.model_copy(update=changes) if changes else profile


def _wav_bytes(seconds: float, rate: int = 16000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buffer.getvalue()


def _plain(text: str, usage: Any = None) -> SimpleNamespace:
    return SimpleNamespace(text=text, logprobs=None, usage=usage)


# --- batch -----------------------------------------------------------------------


async def test_text_only_keyword_profile_request_shape() -> None:
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    fake = install_fake_batch_client(provider, _plain("Hola."))

    await provider.transcribe_file(_wav_bytes(1.0), filename="a.wav", language="es", locale="es-CL")

    kwargs = fake.calls[0]
    assert kwargs["model"] == "gpt-transcribe"
    assert kwargs["response_format"] == "json"
    assert "timestamp_granularities" not in kwargs
    # Plural `languages` replaces singular `language`; only one is sent.
    assert kwargs["language"] is omit
    assert kwargs["extra_body"] == {
        "languages": ["es"],
        "keywords": build_boost_keywords(PACK),
    }
    # Brands travel in `keywords`, so the instruction lists none of them.
    assert kwargs["prompt"] == build_boost_instruction(PACK, include_brand_examples=False)
    assert not any(b.brand in kwargs["prompt"] for b in PACK.drug_brands)


async def test_text_only_response_becomes_estimated_sentence_segments() -> None:
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    install_fake_batch_client(
        provider, _plain("Me duele el abdomen. ¿Desde cuándo? Desde ayer, doctor.")
    )

    result = await provider.transcribe_file(
        _wav_bytes(6.0), filename="a.wav", language="es", locale="es-CL"
    )

    assert result.timing_source == "estimated"
    assert result.model == "gpt-transcribe"
    assert result.duration_seconds == pytest.approx(6.0)
    assert result.language == "es"
    assert result.locale_pack_used == "es-CL"
    assert [s.text for s in result.segments] == [
        "Me duele el abdomen.",
        "¿Desde cuándo?",
        "Desde ayer, doctor.",
    ]
    assert result.segments[0].start_seconds == 0.0
    assert result.segments[-1].end_seconds == pytest.approx(6.0)
    assert all(s.confidence is None and s.words == [] for s in result.segments)
    assert all(s.low_confidence is False for s in result.segments)


async def test_text_only_duration_falls_back_to_reported_usage_seconds() -> None:
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    install_fake_batch_client(
        provider, _plain("Hola. Adiós.", usage=SimpleNamespace(type="duration", seconds=4.0))
    )

    result = await provider.transcribe_file(b"not-a-wav", filename="a.mp3")

    assert result.duration_seconds == 4.0
    assert result.segments[-1].end_seconds == pytest.approx(4.0)


async def test_text_only_without_any_duration_uses_nominal_rate() -> None:
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    install_fake_batch_client(
        provider, _plain("uno dos tres cuatro cinco", usage=SimpleNamespace(type="tokens"))
    )

    result = await provider.transcribe_file(b"not-a-wav", filename="a.mp3")

    assert result.duration_seconds is None
    assert result.segments[-1].end_seconds == pytest.approx(2.0)  # 5 words @ 2.5 words/s


async def test_keywords_with_singular_language_param() -> None:
    profile = _profile("openai/gpt-transcribe", language_param="language")
    provider = OpenAIBatchASRProvider(profile=profile, api_key="sk")
    fake = install_fake_batch_client(provider, _plain("Hola."))

    await provider.transcribe_file(b"x", filename="a.wav", language="es", locale="es-CL")

    kwargs = fake.calls[0]
    assert kwargs["language"] == "es"
    assert kwargs["extra_body"] == {"keywords": build_boost_keywords(PACK)}


async def test_no_locale_means_no_keywords_and_no_prompt() -> None:
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    fake = install_fake_batch_client(provider, _plain("Hola."))

    await provider.transcribe_file(b"x", filename="a.wav", language="es")

    kwargs = fake.calls[0]
    assert kwargs["prompt"] is omit
    assert kwargs["extra_body"] == {"languages": ["es"]}


async def test_no_locale_and_no_language_sends_no_extra_body() -> None:
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    fake = install_fake_batch_client(provider, _plain("Hola."))

    await provider.transcribe_file(b"x", filename="a.wav")

    assert fake.calls[0]["extra_body"] is None


async def test_instruction_prompt_keeps_brand_examples_without_keywords() -> None:
    profile = _profile("openai/gpt-transcribe", keywords=False)
    provider = OpenAIBatchASRProvider(profile=profile, api_key="sk")
    fake = install_fake_batch_client(provider, _plain("Hola."))

    await provider.transcribe_file(b"x", filename="a.wav", language="es", locale="es-CL")

    kwargs = fake.calls[0]
    assert kwargs["prompt"] == build_boost_instruction(PACK)
    assert kwargs["extra_body"] == {"languages": ["es"]}


async def test_prompt_style_none_sends_no_prompt() -> None:
    profile = _profile("openai/gpt-transcribe", prompt_style="none")
    provider = OpenAIBatchASRProvider(profile=profile, api_key="sk")
    fake = install_fake_batch_client(provider, _plain("Hola."))

    await provider.transcribe_file(b"x", filename="a.wav", language="es", locale="es-CL")

    assert fake.calls[0]["prompt"] is omit


async def test_segment_timestamps_request_only_segment_granularity() -> None:
    profile = _profile("openai/whisper-1", timestamps="segment")
    provider = OpenAIBatchASRProvider(profile=profile, api_key="sk")
    fake = install_fake_batch_client(
        provider,
        verbose_response(
            text="Hola.",
            duration=1.0,
            segments=[SimpleNamespace(text="Hola.", start=0.0, end=1.0, avg_logprob=-0.1)],
            words=[],
        ),
    )

    result = await provider.transcribe_file(b"x", filename="a.wav", language="es")

    assert fake.calls[0]["response_format"] == "verbose_json"
    assert fake.calls[0]["timestamp_granularities"] == ["segment"]
    assert result.timing_source == "provider"


async def test_timestamped_profile_without_confidence_ignores_logprobs() -> None:
    profile = _profile("openai/whisper-1", confidence="none")
    provider = OpenAIBatchASRProvider(profile=profile, api_key="sk")
    install_fake_batch_client(
        provider,
        verbose_response(
            text="ruido",
            duration=1.0,
            segments=[SimpleNamespace(text="ruido", start=0.0, end=1.0, avg_logprob=-3.0)],
            words=[],
        ),
    )

    result = await provider.transcribe_file(b"x", filename="a.wav")

    assert result.segments[0].confidence is None
    assert result.segments[0].low_confidence is False


async def test_glossary_profile_with_keywords_sends_both() -> None:
    profile = _profile("openai/whisper-1", keywords=True)
    provider = OpenAIBatchASRProvider(profile=profile, api_key="sk")
    fake = install_fake_batch_client(
        provider, verbose_response(text="", duration=0.0, segments=[], words=[])
    )

    await provider.transcribe_file(b"x", filename="a.wav", language="es", locale="es-CL")

    kwargs = fake.calls[0]
    assert kwargs["prompt"] == build_boost_prompt(PACK)
    assert kwargs["extra_body"] == {"keywords": build_boost_keywords(PACK)}


async def test_provider_errors_are_wrapped() -> None:
    request = httpx.Request("POST", "https://api.openai.com/v1/audio/transcriptions")
    error = RateLimitError(
        "no credits", response=httpx.Response(429, request=request), body=None
    )
    provider = OpenAIBatchASRProvider(profile=_profile("openai/gpt-transcribe"), api_key="sk")
    install_fake_batch_client(provider, error)

    with pytest.raises(ASRProviderError) as excinfo:
        await provider.transcribe_file(b"x", filename="a.wav")

    assert isinstance(excinfo.value.__cause__, RateLimitError)


# --- realtime session config ------------------------------------------------------


def test_live_profile_session_config() -> None:
    config = build_realtime_session_config(
        _profile("openai/gpt-live-transcribe"), language="es", pack=PACK
    )

    assert config == {
        "type": "transcription",
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": 24000},
                "transcription": {
                    "model": "gpt-live-transcribe",
                    "languages": ["es"],
                    "prompt": build_boost_instruction(PACK, include_brand_examples=False),
                    "keywords": build_boost_keywords(PACK),
                },
                # client_commit: no server-side turn detection at all.
                "turn_detection": None,
            }
        },
    }


def test_token_logprobs_profile_requests_logprobs() -> None:
    profile = _profile("openai/gpt-live-transcribe", confidence="token_logprobs")

    config = build_realtime_session_config(profile, language=None, pack=None)

    assert config["include"] == ["item.input_audio_transcription.logprobs"]


def test_server_vad_block_omits_unset_tuning_fields() -> None:
    profile = _profile("openai/gpt-4o-mini-transcribe", vad_threshold=None, vad_silence_ms=None)

    config = build_realtime_session_config(profile, language=None, pack=None)

    assert config["audio"]["input"]["turn_detection"] == {"type": "server_vad"}  # type: ignore[index]


def test_server_vad_block_uses_profile_values() -> None:
    profile = _profile("openai/gpt-4o-mini-transcribe", vad_threshold=0.4, vad_silence_ms=900)

    config = build_realtime_session_config(profile, language=None, pack=None)

    assert config["audio"]["input"]["turn_detection"] == {  # type: ignore[index]
        "type": "server_vad",
        "threshold": 0.4,
        "silence_duration_ms": 900,
    }


def test_glossary_and_none_prompt_styles_in_realtime() -> None:
    glossary = build_realtime_session_config(
        _profile("openai/gpt-4o-mini-transcribe", prompt_style="glossary"),
        language=None,
        pack=PACK,
    )
    none = build_realtime_session_config(
        _profile("openai/gpt-4o-mini-transcribe", prompt_style="none"), language=None, pack=PACK
    )

    assert glossary["audio"]["input"]["transcription"]["prompt"] == build_boost_prompt(PACK)  # type: ignore[index]
    assert "prompt" not in none["audio"]["input"]["transcription"]  # type: ignore[index]


# --- realtime client_commit bridge --------------------------------------------------

LOUD = b"\x10\x27" * 480  # one 20 ms frame at 24 kHz, amplitude 10000
QUIET = b"\x00\x00" * 480


def _audio(frames: bytes, ms: int) -> bytes:
    return frames * (ms // 20)


async def test_client_commit_bridge_commits_at_end_of_speech(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finals: list[TranscriptSegment] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    transcriber = OpenAIRealtimeTranscriber(
        profile=_profile("openai/gpt-live-transcribe"),
        api_key="sk",
        language="es",
        on_final_segment=on_final,
    )
    sessions, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        await transcriber.append_pcm16(_audio(LOUD, 1000))  # 1.0 s speech
        assert connection.input_audio_buffer.commit.await_count == 0
        await transcriber.append_pcm16(_audio(QUIET, 800))  # 0.8 s silence -> end of turn
        assert connection.input_audio_buffer.commit.await_count == 1
        assert connection.input_audio_buffer.commit.await_args.kwargs == {
            "event_id": "evt_bridge_commit_1"
        }
        # Audio arriving before the server acknowledges the commit must not
        # stretch the committed turn's span.
        await transcriber.append_pcm16(_audio(QUIET, 400))
        connection.push("input_audio_buffer.committed", item_id="item_1")
        connection.push(
            "conversation.item.input_audio_transcription.completed",
            item_id="item_1",
            transcript="Me duele.",
            logprobs=None,
        )
        await connection.settle()
        connection.close()

    assert sessions[0]["audio"]["input"]["turn_detection"] is None
    assert "include" not in sessions[0]
    assert len(finals) == 1
    assert finals[0].text == "Me duele."
    assert (finals[0].start_seconds, finals[0].end_seconds) == (0.0, pytest.approx(1.8))
    assert finals[0].confidence is None
    assert transcriber.build_result().timing_source == "audio_clock"


async def test_server_vad_profile_never_commits_from_the_bridge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcriber = OpenAIRealtimeTranscriber(
        profile=_profile("openai/gpt-4o-mini-transcribe"), api_key="sk"
    )
    _, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        await transcriber.append_pcm16(_audio(LOUD, 1000) + _audio(QUIET, 1000))
        assert connection.input_audio_buffer.commit.await_count == 0
        connection.close()


async def test_out_of_order_completions_are_released_in_turn_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finals: list[TranscriptSegment] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    transcriber = OpenAIRealtimeTranscriber(
        profile=_profile("openai/gpt-4o-mini-transcribe"), api_key="sk", on_final_segment=on_final
    )
    _, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        for item_id in ("item_a", "item_b", "item_c"):
            await transcriber.append_pcm16(b"\x00\x00" * 24000)  # 1 s per turn
            connection.push("input_audio_buffer.committed", item_id=item_id)
            await connection.settle()
        for item_id, text in (("item_c", "tres"), ("item_a", "uno")):
            connection.push(
                "conversation.item.input_audio_transcription.completed",
                item_id=item_id,
                transcript=text,
                logprobs=None,
            )
        await connection.settle()
        # item_b still pending: only "uno" can be released so far.
        assert [s.text for s in finals] == ["uno"]
        connection.push(
            "conversation.item.input_audio_transcription.completed",
            item_id="item_b",
            transcript="dos",
            logprobs=None,
        )
        await connection.settle()
        connection.close()

    assert [s.text for s in finals] == ["uno", "dos", "tres"]
    assert [s.index for s in finals] == [0, 1, 2]
    assert [(s.start_seconds, s.end_seconds) for s in finals] == [
        (0.0, 1.0),
        (1.0, 2.0),
        (2.0, 3.0),
    ]


async def test_turn_that_never_completes_is_skipped_at_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finals: list[TranscriptSegment] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    transcriber = OpenAIRealtimeTranscriber(
        profile=_profile("openai/gpt-4o-mini-transcribe"), api_key="sk", on_final_segment=on_final
    )
    _, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        connection.push("input_audio_buffer.committed", item_id="lost")
        connection.push("input_audio_buffer.committed", item_id="later")
        connection.push(
            "conversation.item.input_audio_transcription.completed",
            item_id="later",
            transcript="después",
            logprobs=None,
        )
        await connection.settle()
        assert finals == []  # held behind "lost"
        connection.close()

    assert [s.text for s in finals] == ["después"]


async def test_rejected_bridge_commit_folds_its_audio_into_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finals: list[TranscriptSegment] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    transcriber = OpenAIRealtimeTranscriber(
        profile=_profile("openai/gpt-live-transcribe"), api_key="sk", on_final_segment=on_final
    )
    _, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        await transcriber.append_pcm16(_audio(LOUD, 500) + _audio(QUIET, 700))  # commit 1
        connection.push(
            "error",
            error=SimpleNamespace(
                event_id="evt_bridge_commit_1", code="input_audio_buffer_commit_empty"
            ),
        )
        await connection.settle()
        await transcriber.append_pcm16(_audio(LOUD, 500) + _audio(QUIET, 700))  # commit 2
        connection.push("input_audio_buffer.committed", item_id="item_2")
        connection.push(
            "conversation.item.input_audio_transcription.completed",
            item_id="item_2",
            transcript="hola",
            logprobs=None,
        )
        await connection.settle()
        connection.close()

    assert connection.input_audio_buffer.commit.await_count == 3  # 2 bridge + teardown
    assert [(s.start_seconds, s.end_seconds) for s in finals] == [
        (0.0, pytest.approx(2.4))
    ]
