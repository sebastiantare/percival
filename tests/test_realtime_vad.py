"""Bridge-side voice-activity detector (asr/realtime_vad.py) -- pure logic,
no network."""

import math
import struct

from percival.asr.realtime_vad import DEFAULT_SILENCE_MS, EnergyVAD, frame_rms

FRAME_SAMPLES = 480  # 20 ms at 24 kHz


def _tone(ms: int, amplitude: int) -> bytes:
    samples = FRAME_SAMPLES * ms // 20
    return b"".join(
        struct.pack("<h", int(amplitude * math.sin(2 * math.pi * 440 * i / 24000)))
        for i in range(samples)
    )


def _silence(ms: int) -> bytes:
    return b"\x00\x00" * (FRAME_SAMPLES * ms // 20)


def _commit_points(vad: EnergyVAD, audio: bytes, chunk_bytes: int) -> list[int]:
    """Byte offsets (end of chunk) at which feed() reported end of speech."""
    points = []
    for start in range(0, len(audio), chunk_bytes):
        if vad.feed(audio[start : start + chunk_bytes]):
            points.append(min(start + chunk_bytes, len(audio)))
    return points


def test_frame_rms() -> None:
    assert frame_rms(b"") == 0.0
    assert frame_rms(_silence(20)) == 0.0
    assert frame_rms(struct.pack("<hh", 1000, -1000)) == 1000.0
    assert frame_rms(struct.pack("<h", 3000) + b"\x01") == 3000.0  # odd trailing byte ignored


def test_default_silence_window_is_700_ms() -> None:
    assert DEFAULT_SILENCE_MS == 700
    assert EnergyVAD().silence_ms == 700


def test_speech_then_silence_commits_once_after_the_silence_window() -> None:
    vad = EnergyVAD()
    assert vad.feed(_tone(1000, 8000)) is False
    assert vad.in_turn is True

    assert vad.feed(_silence(680)) is False  # not yet 700 ms
    assert vad.feed(_silence(20)) is True  # exactly 700 ms of quiet
    assert vad.in_turn is False
    assert vad.feed(_silence(2000)) is False  # silence alone never commits again


def test_pause_shorter_than_the_window_keeps_the_turn_open() -> None:
    vad = EnergyVAD()
    audio = _tone(500, 8000) + _silence(500) + _tone(500, 8000) + _silence(700)

    points = _commit_points(vad, audio, chunk_bytes=len(audio))

    assert points == [len(audio)]


def test_blip_shorter_than_min_speech_never_commits() -> None:
    vad = EnergyVAD(min_speech_ms=250)

    assert vad.feed(_tone(100, 8000) + _silence(1500)) is False
    assert vad.in_turn is False  # reset, ready for the next turn


def test_quiet_audio_below_threshold_is_silence() -> None:
    vad = EnergyVAD(rms_threshold=500)

    assert vad.feed(_tone(1000, 300) + _silence(1000)) is False  # RMS ~212
    assert vad.in_turn is False


def test_threshold_is_configurable() -> None:
    vad = EnergyVAD(rms_threshold=100)

    assert vad.feed(_tone(1000, 300) + _silence(700)) is True


def test_chunk_size_does_not_change_the_result() -> None:
    audio = _tone(600, 8000) + _silence(800) + _tone(400, 8000) + _silence(900)
    reference = _commit_points(EnergyVAD(), audio, chunk_bytes=960)  # one frame per chunk

    # Odd, frame-misaligned chunk sizes land each commit in the chunk that
    # contains the same frame.
    for chunk in (77, 1001, 4800, 9601):
        points = _commit_points(EnergyVAD(), audio, chunk_bytes=chunk)
        assert len(points) == 2
        for got, want in zip(points, reference, strict=True):
            assert want <= got < want + chunk


def test_two_turns_commit_twice() -> None:
    vad = EnergyVAD()
    audio = _tone(600, 8000) + _silence(800) + _tone(600, 8000) + _silence(800)

    assert len(_commit_points(vad, audio, chunk_bytes=960)) == 2


def test_continuous_sound_is_cut_by_the_max_turn_safety_valve() -> None:
    vad = EnergyVAD(max_turn_ms=2000)

    points = _commit_points(vad, _tone(5000, 8000), chunk_bytes=960)

    assert len(points) == 2  # at 2 s and 4 s


def test_max_turn_can_be_disabled() -> None:
    vad = EnergyVAD(max_turn_ms=None)

    assert _commit_points(vad, _tone(5000, 8000), chunk_bytes=960) == []


def test_silence_window_is_configurable() -> None:
    vad = EnergyVAD(silence_ms=300)

    assert vad.feed(_tone(500, 8000) + _silence(300)) is True
