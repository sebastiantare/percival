"""Segments for text-only ASR responses -- plan decision V4 ("Percival
derives timing").

Some batch profiles (timestamps = "none") return the transcript as one plain
string. Provenance spans cite segment ids, so the text is split into
sentence-level segments here and each gets an *estimated* start/end: the
audio duration is spread over the sentences in proportion to their length.
Transcripts built this way record timing_source = "estimated"; confidence
stays None (the provider gave none) and no word timings exist.

Pure functions, no I/O -- unit-tested in tests/test_text_segments.py.
"""

import io
import re
import wave

from percival.asr.models import TranscriptSegment

# Used only when the audio duration is unknown (not a readable WAV and the
# provider reported none): ~150 words per minute, a typical conversational
# speaking rate. Purely a placeholder scale for the estimated timings.
NOMINAL_WORDS_PER_SECOND = 2.5

# Unpunctuated runs longer than this are cut at word boundaries, so one
# missing full stop can't produce a single segment spanning minutes of audio.
MAX_WORDS_PER_SEGMENT = 50

# Abbreviations whose trailing period must not end a sentence. Deliberately
# short: unit symbols (mg, ml, kg) take no period in Spanish, so "400 mg."
# is a sentence end, and "No." / "etc." end sentences too often to list.
_ABBREVIATIONS = frozenset(
    {
        "dr", "dra", "sr", "sra", "srta", "ud", "uds", "vd", "vds", "lic",
        "prof", "aprox", "nro", "núm", "pág", "tel", "av", "vs", "ej", "p.ej",
    }
)  # fmt: skip

_CLOSERS = "\"'»”’)]"
# A sentence ends at . ? ! or … (optionally followed by closing quotes or
# brackets) when whitespace follows.
_END_RE = re.compile(rf"[.?!…]+[{re.escape(_CLOSERS)}]*(?=\s)")
# An opening ¿ or ¡ followed by an uppercase letter starts a new sentence even
# when the previous one lost its final punctuation -- unless a comma, colon or
# semicolon shows the question/exclamation is embedded in the same sentence.
_OPENER_RE = re.compile(r"(?<=[^\s,;:])\s+(?=[¿¡][A-ZÁÉÍÓÚÑÜ])")


def _ends_with_abbreviation(chunk: str) -> bool:
    match = re.search(r"([\w.]+)\.$", chunk)
    if match is None:
        return False
    return match.group(1).casefold() in _ABBREVIATIONS


def _split_on_terminal_punctuation(text: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    for match in _END_RE.finditer(text):
        end = match.end()
        candidate = text[start:end]
        if candidate.rstrip(_CLOSERS).endswith(".") and _ends_with_abbreviation(
            candidate.rstrip(_CLOSERS)
        ):
            continue
        pieces.append(candidate)
        start = end
    pieces.append(text[start:])
    return pieces


def _cap_length(sentence: str, max_words: int) -> list[str]:
    words = sentence.split()
    if len(words) <= max_words:
        return [sentence]
    return [" ".join(words[i : i + max_words]) for i in range(0, len(words), max_words)]


def split_sentences(text: str, *, max_words: int = MAX_WORDS_PER_SEGMENT) -> list[str]:
    """Spanish-aware sentence split: ends at . ? ! … (not after common
    abbreviations such as "Dr." or "mg.", not inside decimals like "2.5"),
    starts a new sentence at ¿/¡ + capital, keeps ¿ ¡ attached to their
    sentence. Empty input gives no sentences."""
    sentences: list[str] = []
    for piece in _split_on_terminal_punctuation(text):
        for part in _OPENER_RE.split(piece):
            cleaned = " ".join(part.split())
            if cleaned:
                sentences.extend(_cap_length(cleaned, max_words))
    return sentences


def wav_duration_seconds(audio: bytes) -> float | None:
    """Duration from a WAV header, or None if `audio` isn't a WAV the stdlib
    can read. Capped by the bytes actually present, so a streaming-style
    header with a placeholder data size can't claim hours of audio."""
    try:
        with wave.open(io.BytesIO(audio), "rb") as wav:
            rate = wav.getframerate()
            bytes_per_frame = wav.getsampwidth() * wav.getnchannels()
            frames = wav.getnframes()
    except (wave.Error, EOFError, ValueError):
        return None
    if rate <= 0 or bytes_per_frame <= 0:
        return None
    from_header = frames / rate
    from_size = len(audio) / (bytes_per_frame * rate)
    return min(from_header, from_size)


def nominal_duration_seconds(text: str) -> float:
    return len(text.split()) / NOMINAL_WORDS_PER_SECOND


def estimate_segments(text: str, duration_seconds: float | None) -> list[TranscriptSegment]:
    """Sentence segments with start/end spread over `duration_seconds` in
    proportion to each sentence's character count (falls back to a nominal
    speaking rate when the duration is unknown)."""
    sentences = split_sentences(text)
    if not sentences:
        return []
    total = duration_seconds if duration_seconds is not None else nominal_duration_seconds(text)
    weights = [len(s) for s in sentences]
    weight_sum = sum(weights)

    segments: list[TranscriptSegment] = []
    cursor = 0
    for index, (sentence, weight) in enumerate(zip(sentences, weights, strict=True)):
        start = total * cursor / weight_sum
        cursor += weight
        end = total * cursor / weight_sum
        segments.append(
            TranscriptSegment(
                index=index,
                text=sentence,
                start_seconds=round(start, 3),
                end_seconds=round(end, 3),
                words=[],
                confidence=None,
                low_confidence=False,
            )
        )
    return segments
