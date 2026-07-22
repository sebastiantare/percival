from percival.asr.realtime_timing import TurnBoundaryTracker, seconds_for_pcm16_bytes


def test_seconds_for_pcm16_bytes() -> None:
    one_second = 24000 * 2  # 24kHz, 16-bit mono
    assert seconds_for_pcm16_bytes(one_second) == 1.0
    assert seconds_for_pcm16_bytes(0) == 0.0


def test_tracker_single_turn() -> None:
    tracker = TurnBoundaryTracker()
    tracker.append(b"\x00" * 24000 * 2)  # 1 second of audio

    start, end = tracker.commit()

    assert start == 0.0
    assert end == 1.0


def test_tracker_multiple_turns_are_contiguous() -> None:
    tracker = TurnBoundaryTracker()
    tracker.append(b"\x00" * 24000 * 2)
    first = tracker.commit()

    tracker.append(b"\x00" * 24000 * 1)  # 0.5s more
    second = tracker.commit()

    assert first == (0.0, 1.0)
    assert second == (1.0, 1.5)


def test_tracker_commit_with_no_new_audio_is_zero_length() -> None:
    tracker = TurnBoundaryTracker()
    tracker.append(b"\x00" * 24000 * 2)
    tracker.commit()

    start, end = tracker.commit()

    assert start == end == 1.0
