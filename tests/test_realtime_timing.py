from percival.asr.realtime_timing import (
    TurnBoundaryTracker,
    TurnSequencer,
    seconds_for_pcm16_bytes,
)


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


def test_tracker_reopen_from_undoes_a_rejected_commit() -> None:
    tracker = TurnBoundaryTracker()
    tracker.append(b"\x00" * 24000 * 2)
    rejected = tracker.commit()
    tracker.reopen_from(rejected[0])
    tracker.append(b"\x00" * 24000 * 2)

    assert tracker.commit() == (0.0, 2.0)


def test_sequencer_in_order_completions_release_immediately() -> None:
    seq: TurnSequencer[str] = TurnSequencer()
    seq.committed("a", (0.0, 1.0))
    seq.committed("b", (1.0, 2.0))

    assert seq.span("a") == (0.0, 1.0)
    assert seq.completed("a", "uno") == ["uno"]
    assert seq.completed("b", "dos") == ["dos"]
    assert seq.drain() == []


def test_sequencer_holds_later_turns_until_earlier_ones_finish() -> None:
    seq: TurnSequencer[str] = TurnSequencer()
    for item in ("a", "b", "c"):
        seq.committed(item, (0.0, 0.0))

    assert seq.completed("c", "tres") == []
    assert seq.completed("b", "dos") == []
    assert seq.completed("a", "uno") == ["uno", "dos", "tres"]


def test_sequencer_failed_turn_is_skipped_without_blocking() -> None:
    seq: TurnSequencer[str] = TurnSequencer()
    seq.committed("a", (0.0, 1.0))
    seq.committed("b", (1.0, 2.0))

    assert seq.completed("b", "dos") == []
    assert seq.failed("a") == ["dos"]


def test_sequencer_unknown_item_is_released_with_zero_span() -> None:
    seq: TurnSequencer[str] = TurnSequencer()

    assert seq.span("ghost") == (0.0, 0.0)
    assert seq.completed("ghost", "x") == ["x"]
    assert seq.failed("ghost") == []


def test_sequencer_drain_skips_turns_that_never_completed() -> None:
    seq: TurnSequencer[str] = TurnSequencer()
    seq.committed("a", (0.0, 1.0))
    seq.committed("b", (1.0, 2.0))
    seq.completed("b", "dos")

    assert seq.drain() == ["dos"]
    assert seq.drain() == []


def test_sequencer_gives_up_on_a_stuck_turn_after_max_held() -> None:
    seq: TurnSequencer[str] = TurnSequencer(max_held=2)
    for item in ("stuck", "b", "c", "d"):
        seq.committed(item, (0.0, 0.0))
    seq.committed("e", (4.0, 5.0))

    assert seq.completed("b", "b") == []
    assert seq.completed("c", "c") == []
    assert seq.completed("d", "d") == ["b", "c", "d"]  # 3 held > max_held 2
    # The stuck turn's span survives, so a late completion keeps its timing.
    assert seq.span("stuck") == (0.0, 0.0)
    assert seq.completed("stuck", "late") == ["late"]
    assert seq.completed("e", "e") == ["e"]
