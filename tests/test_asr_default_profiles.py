"""Characterization tests for the two default ASR profiles.

Written against the pre-catalog code (whisper-1 batch hard-wired in
openai_provider.py, gpt-4o-mini-transcribe hard-wired in openai_realtime.py)
and kept unchanged through the move to capability-driven adapters: the
requests the default profiles send, and how their responses become segments,
must stay exactly what they were. Mocked OpenAI client, no network.
"""

from types import SimpleNamespace

import pytest

from percival.asr.openai_provider import OpenAIBatchASRProvider
from percival.asr.openai_realtime import OpenAIRealtimeTranscriber
from percival.locale.packs import build_boost_instruction, build_boost_prompt, load_locale_pack
from tests.openai_fakes import install_fake_batch_client, install_fake_realtime, verbose_response


def _whisper_response() -> SimpleNamespace:
    return verbose_response(
        text="Me duele el abdomen. Tomo ibuprofeno.",
        duration=3.0,
        segments=[
            SimpleNamespace(text=" Me duele el abdomen.", start=0.0, end=1.4, avg_logprob=-0.1),
            SimpleNamespace(text=" Tomo ibuprofeno.", start=1.4, end=3.0, avg_logprob=-1.5),
        ],
        words=[
            SimpleNamespace(word="Me", start=0.0, end=0.2),
            SimpleNamespace(word="duele", start=0.2, end=0.6),
            SimpleNamespace(word="Tomo", start=1.5, end=1.9),
        ],
    )


async def test_default_batch_request_is_unchanged() -> None:
    provider = OpenAIBatchASRProvider(api_key="sk-test")
    fake = install_fake_batch_client(provider, _whisper_response())

    await provider.transcribe_file(
        b"RIFF-not-really", filename="audio.wav", language="es", locale="es-CL"
    )

    assert len(fake.calls) == 1
    kwargs = dict(fake.calls[0])
    assert kwargs.pop("extra_body", None) is None
    assert kwargs == {
        "model": "whisper-1",
        "file": ("audio.wav", b"RIFF-not-really"),
        "response_format": "verbose_json",
        "timestamp_granularities": ["segment", "word"],
        "language": "es",
        "prompt": build_boost_prompt(load_locale_pack("es-CL").pack),
    }


async def test_default_batch_request_without_locale_or_language_omits_them() -> None:
    from openai import omit

    provider = OpenAIBatchASRProvider(api_key="sk-test")
    fake = install_fake_batch_client(provider, _whisper_response())

    await provider.transcribe_file(b"x", filename="audio.mp3")

    kwargs = fake.calls[0]
    assert kwargs["language"] is omit
    assert kwargs["prompt"] is omit
    assert kwargs.get("extra_body") is None


async def test_default_batch_result_uses_provider_segments() -> None:
    provider = OpenAIBatchASRProvider(api_key="sk-test")
    install_fake_batch_client(provider, _whisper_response())

    result = await provider.transcribe_file(
        b"x", filename="audio.wav", language="es", locale="es-CL"
    )

    assert result.provider == "openai"
    assert result.model == "whisper-1"
    assert result.duration_seconds == 3.0
    assert result.language == "spanish"
    assert result.locale_pack_used == "es-CL"
    assert result.locale_pack_fallback is False
    assert [s.text for s in result.segments] == ["Me duele el abdomen.", "Tomo ibuprofeno."]
    assert [(s.start_seconds, s.end_seconds) for s in result.segments] == [(0.0, 1.4), (1.4, 3.0)]
    assert [w.text for w in result.segments[0].words] == ["Me", "duele"]
    assert [w.text for w in result.segments[1].words] == ["Tomo"]
    assert result.segments[0].low_confidence is False
    assert result.segments[1].low_confidence is True


async def test_default_realtime_session_config_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcriber = OpenAIRealtimeTranscriber(api_key="sk-test", language="es", locale="es-CL")
    sessions, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        connection.close()

    assert sessions == [
        {
            "type": "transcription",
            "include": ["item.input_audio_transcription.logprobs"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcm", "rate": 24000},
                    "transcription": {
                        "model": "gpt-4o-mini-transcribe",
                        "language": "es",
                        "prompt": build_boost_instruction(load_locale_pack("es-CL").pack),
                    },
                    "turn_detection": {
                        "type": "server_vad",
                        "threshold": 0.6,
                        "silence_duration_ms": 700,
                    },
                }
            },
        }
    ]


async def test_default_realtime_session_config_without_locale_or_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcriber = OpenAIRealtimeTranscriber(api_key="sk-test")
    sessions, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        connection.close()

    transcription = sessions[0]["audio"]["input"]["transcription"]
    assert transcription == {"model": "gpt-4o-mini-transcribe"}


async def test_default_realtime_turns_become_segments_with_audio_clock_timing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finals = []

    async def on_final(segment: object) -> None:
        finals.append(segment)

    transcriber = OpenAIRealtimeTranscriber(
        api_key="sk-test", language="es", locale="es-CL", on_final_segment=on_final
    )
    _, connection = install_fake_realtime(monkeypatch, transcriber)

    async with transcriber:
        await transcriber.append_pcm16(b"\x00\x00" * 24000)  # 1.0 s
        connection.push("input_audio_buffer.committed", item_id="item_1")
        await connection.settle()
        await transcriber.append_pcm16(b"\x00\x00" * 12000)  # 0.5 s
        connection.push("input_audio_buffer.committed", item_id="item_2")
        await connection.settle()
        connection.push(
            "conversation.item.input_audio_transcription.completed",
            item_id="item_1",
            transcript=" Me duele el abdomen. ",
            logprobs=[SimpleNamespace(logprob=-0.2), SimpleNamespace(logprob=-0.4)],
        )
        connection.push(
            "conversation.item.input_audio_transcription.completed",
            item_id="item_2",
            transcript="Tomo ibuprofeno.",
            logprobs=None,
        )
        connection.close()

    # The server-VAD profile never commits from the bridge during the
    # session; only the existing best-effort flush on teardown.
    assert connection.input_audio_buffer.commit.await_count == 1
    assert connection.input_audio_buffer.append.await_count == 2

    result = transcriber.build_result()
    assert result.provider == "openai-realtime"
    assert result.model == "gpt-4o-mini-transcribe"
    assert result.duration_seconds == 1.5
    assert [s.text for s in result.segments] == ["Me duele el abdomen.", "Tomo ibuprofeno."]
    assert [(s.start_seconds, s.end_seconds) for s in result.segments] == [(0.0, 1.0), (1.0, 1.5)]
    assert result.segments[0].confidence == pytest.approx(0.7)
    assert result.segments[1].confidence is None
    assert [s.index for s in finals] == [0, 1]
