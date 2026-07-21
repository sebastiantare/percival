from datetime import UTC, datetime, timedelta

import pytest

from percival.ingestion.streaming import (
    MalformedChunkFrameError,
    NoOpenPauseIntervalError,
    UnsupportedCodecError,
    classify_chunk_sequence,
    encode_chunk_frame,
    is_idle_timed_out,
    parse_chunk_frame,
    record_pause_end,
    record_pause_start,
    validate_codec,
)

# --- codec validation --------------------------------------------------


def test_validate_codec_accepts_pcm16() -> None:
    validate_codec("pcm16")


def test_validate_codec_accepts_opus() -> None:
    validate_codec("opus")


def test_validate_codec_rejects_unknown() -> None:
    with pytest.raises(UnsupportedCodecError) as exc_info:
        validate_codec("flac")
    assert exc_info.value.codec == "flac"


# --- chunk framing -------------------------------------------------------


def test_encode_then_parse_roundtrip() -> None:
    frame = encode_chunk_frame(42, b"audio-bytes-here")
    seq, audio = parse_chunk_frame(frame)
    assert seq == 42
    assert audio == b"audio-bytes-here"


def test_encode_chunk_frame_seq_zero() -> None:
    frame = encode_chunk_frame(0, b"x")
    seq, audio = parse_chunk_frame(frame)
    assert seq == 0
    assert audio == b"x"


def test_parse_chunk_frame_empty_audio_is_valid() -> None:
    frame = encode_chunk_frame(5, b"")
    seq, audio = parse_chunk_frame(frame)
    assert seq == 5
    assert audio == b""


def test_parse_chunk_frame_too_short_raises() -> None:
    with pytest.raises(MalformedChunkFrameError):
        parse_chunk_frame(b"\x00\x01")  # only 2 bytes, header needs 4


def test_parse_chunk_frame_exactly_header_size_is_valid_empty_audio() -> None:
    seq, audio = parse_chunk_frame(b"\x00\x00\x00\x07")
    assert seq == 7
    assert audio == b""


# --- sequence classification ----------------------------------------------


def test_first_chunk_expected_seq_zero() -> None:
    outcome = classify_chunk_sequence(None, 0)
    assert outcome.kind == "accepted"


def test_first_chunk_nonzero_is_a_gap() -> None:
    outcome = classify_chunk_sequence(None, 3)
    assert outcome.kind == "gap"
    assert outcome.expected == 0


def test_next_in_order_chunk_accepted() -> None:
    outcome = classify_chunk_sequence(5, 6)
    assert outcome.kind == "accepted"


def test_resend_of_already_acked_chunk_is_duplicate() -> None:
    outcome = classify_chunk_sequence(5, 3)
    assert outcome.kind == "duplicate"


def test_resend_of_exact_last_acked_is_duplicate() -> None:
    outcome = classify_chunk_sequence(5, 5)
    assert outcome.kind == "duplicate"


def test_skipping_ahead_is_a_gap_with_expected_value() -> None:
    outcome = classify_chunk_sequence(5, 9)
    assert outcome.kind == "gap"
    assert outcome.expected == 6


# --- idle timeout ----------------------------------------------------------


def test_not_idle_before_timeout() -> None:
    now = datetime.now(UTC)
    last_activity = now - timedelta(minutes=5)
    assert is_idle_timed_out(last_activity, timeout_seconds=900, now=now) is False


def test_idle_after_timeout() -> None:
    now = datetime.now(UTC)
    last_activity = now - timedelta(minutes=16)
    assert is_idle_timed_out(last_activity, timeout_seconds=900, now=now) is True


def test_idle_exactly_at_boundary_counts_as_timed_out() -> None:
    now = datetime.now(UTC)
    last_activity = now - timedelta(seconds=900)
    assert is_idle_timed_out(last_activity, timeout_seconds=900, now=now) is True


# --- pause interval bookkeeping ---------------------------------------------


def test_record_pause_start_appends_open_interval() -> None:
    at = datetime.now(UTC)
    intervals = record_pause_start([], at=at)
    assert len(intervals) == 1
    assert intervals[0]["start"] == at.isoformat()
    assert intervals[0]["end"] is None


def test_record_pause_end_closes_the_open_interval() -> None:
    start = datetime.now(UTC)
    end = start + timedelta(seconds=30)
    intervals = record_pause_start([], at=start)
    intervals = record_pause_end(intervals, at=end)
    assert len(intervals) == 1
    assert intervals[0]["end"] == end.isoformat()


def test_record_pause_end_without_open_interval_raises() -> None:
    with pytest.raises(NoOpenPauseIntervalError):
        record_pause_end([], at=datetime.now(UTC))


def test_record_pause_end_twice_raises_on_second_call() -> None:
    start = datetime.now(UTC)
    intervals = record_pause_start([], at=start)
    intervals = record_pause_end(intervals, at=start + timedelta(seconds=10))
    with pytest.raises(NoOpenPauseIntervalError):
        record_pause_end(intervals, at=start + timedelta(seconds=20))


def test_multiple_pause_cycles_accumulate() -> None:
    t0 = datetime.now(UTC)
    intervals: list[dict[str, object]] = []
    intervals = record_pause_start(intervals, at=t0)
    intervals = record_pause_end(intervals, at=t0 + timedelta(seconds=10))
    intervals = record_pause_start(intervals, at=t0 + timedelta(seconds=20))
    intervals = record_pause_end(intervals, at=t0 + timedelta(seconds=25))
    assert len(intervals) == 2
    assert all(i["end"] is not None for i in intervals)
