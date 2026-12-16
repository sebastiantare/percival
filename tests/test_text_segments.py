"""Sentence segmentation and estimated timing for text-only ASR responses
(asr/text_segments.py) -- pure logic, no network."""

import io
import struct
import wave
from pathlib import Path

import pytest

from percival.asr.text_segments import (
    estimate_segments,
    nominal_duration_seconds,
    split_sentences,
    wav_duration_seconds,
)

_FIXTURE = Path(__file__).parent / "fixtures" / "es_sample_consultation.wav"


def test_splits_on_spanish_terminal_punctuation() -> None:
    text = "Buenos días. ¿Qué le pasa? ¡Me duele mucho! Bueno… veamos."

    assert split_sentences(text) == [
        "Buenos días.",
        "¿Qué le pasa?",
        "¡Me duele mucho!",
        "Bueno…",
        "veamos.",
    ]


def test_inverted_marks_start_a_sentence_when_punctuation_is_missing() -> None:
    assert split_sentences("Me duele mucho ¿Desde cuándo le duele?") == [
        "Me duele mucho",
        "¿Desde cuándo le duele?",
    ]


def test_embedded_question_after_comma_stays_in_its_sentence() -> None:
    assert split_sentences("Le pregunto, ¿Le duele al comer?") == [
        "Le pregunto, ¿Le duele al comer?"
    ]


def test_abbreviations_and_decimals_do_not_end_sentences() -> None:
    text = "La Dra. Pérez indicó 2.5 mg de algo. Tome 400 mg. Vuelva el lunes."

    assert split_sentences(text) == [
        "La Dra. Pérez indicó 2.5 mg de algo.",
        "Tome 400 mg.",
        "Vuelva el lunes.",
    ]


def test_closing_quotes_stay_with_their_sentence() -> None:
    assert split_sentences('Dijo «me duele». Luego se fue.') == [
        "Dijo «me duele».",
        "Luego se fue.",
    ]


def test_whitespace_is_normalized_and_empty_text_gives_nothing() -> None:
    assert split_sentences("  Hola.\n\n  Adiós.  ") == ["Hola.", "Adiós."]
    assert split_sentences("") == []
    assert split_sentences("   ") == []


def test_unpunctuated_text_is_capped_by_word_count() -> None:
    text = " ".join(f"p{i}" for i in range(120))

    sentences = split_sentences(text, max_words=50)

    assert [len(s.split()) for s in sentences] == [50, 50, 20]


def test_estimated_segments_cover_the_duration_proportionally() -> None:
    first, second = "Hola.", "Me duele el abdomen desde ayer."

    segments = estimate_segments(f"{first} {second}", 9.0)

    assert [s.text for s in segments] == [first, second]
    assert [s.index for s in segments] == [0, 1]
    assert segments[0].start_seconds == 0.0
    assert segments[0].end_seconds == segments[1].start_seconds
    assert segments[-1].end_seconds == pytest.approx(9.0)
    share = len(first) / (len(first) + len(second))
    assert segments[0].end_seconds == pytest.approx(9.0 * share, abs=0.001)
    assert all(s.confidence is None and s.words == [] for s in segments)
    assert all(s.low_confidence is False for s in segments)


def test_estimated_segments_without_duration_use_nominal_rate() -> None:
    text = "Uno dos tres. Cuatro cinco."

    segments = estimate_segments(text, None)

    assert segments[-1].end_seconds == pytest.approx(nominal_duration_seconds(text))
    assert nominal_duration_seconds(text) == pytest.approx(2.0)


def test_estimated_segments_of_empty_text() -> None:
    assert estimate_segments("", 5.0) == []


def _wav(frames: int, rate: int = 8000) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * frames)
    return buffer.getvalue()


def test_wav_duration_from_header() -> None:
    assert wav_duration_seconds(_wav(16000)) == pytest.approx(2.0)


def test_wav_duration_caps_placeholder_header_sizes() -> None:
    # The repo's own fixture is written with streaming-style 0xFFFFFFFF
    # sizes; the header alone would claim ~24 hours.
    assert wav_duration_seconds(_FIXTURE.read_bytes()) == pytest.approx(9.06, abs=0.01)


def test_wav_duration_of_non_wav_is_none() -> None:
    assert wav_duration_seconds(b"ID3\x03not a wav") is None
    assert wav_duration_seconds(b"") is None
    assert wav_duration_seconds(b"RIFF" + struct.pack("<I", 4) + b"WAVE") is None
