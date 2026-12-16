"""Bridge-side voice-activity detection for realtime profiles with
turn_detection = "client_commit" (plan section 3.3 rule 3).

Some realtime models have no server-side VAD: the session is opened with
`turn_detection: null` and the client must call input_audio_buffer.commit()
at each end of speech. This module decides *when*: RMS energy over short
PCM16 frames, a turn ends after `silence_ms` of quiet following at least
`min_speech_ms` of loud frames. Quieter blips never commit (they stay in the
provider's buffer and ride along with the next real turn) -- committing
near-silent turns is what made the server-VAD path hallucinate text in July.

Pure logic, no I/O -- the WebSocket side lives in asr/openai_realtime.py,
mirroring the realtime_timing.py split. Unit-tested in
tests/test_realtime_vad.py.

The energy threshold is NOT tuned against real clinic audio (none exists
yet); the 700 ms silence window is the value tuned live for server VAD.
"""

import math
import sys
from array import array
from dataclasses import dataclass, field

BYTES_PER_SAMPLE = 2  # PCM16

# RMS on the int16 scale (full scale 32767). 500 is about -36 dBFS: above a
# quiet room's noise floor, below normal close-microphone speech.
DEFAULT_RMS_THRESHOLD = 500.0
DEFAULT_SILENCE_MS = 700
DEFAULT_MIN_SPEECH_MS = 250
DEFAULT_FRAME_MS = 20
# Safety valve: a turn that never sees `silence_ms` of quiet (continuous
# speech, or background noise above the threshold) is committed anyway after
# this long, so final text still arrives during the session.
DEFAULT_MAX_TURN_MS = 30_000


def frame_rms(frame: bytes) -> float:
    """Root-mean-square amplitude of little-endian PCM16 samples."""
    usable = len(frame) - len(frame) % BYTES_PER_SAMPLE
    if usable == 0:
        return 0.0
    samples = array("h")
    samples.frombytes(frame[:usable])
    if sys.byteorder == "big":
        samples.byteswap()
    return math.sqrt(math.sumprod(samples, samples) / len(samples))


@dataclass
class EnergyVAD:
    """One instance per streaming session. feed() takes audio chunks of any
    size and reports whether a turn ended inside them."""

    sample_rate_hz: int = 24000
    rms_threshold: float = DEFAULT_RMS_THRESHOLD
    silence_ms: int = DEFAULT_SILENCE_MS
    min_speech_ms: int = DEFAULT_MIN_SPEECH_MS
    max_turn_ms: int | None = DEFAULT_MAX_TURN_MS
    frame_ms: int = DEFAULT_FRAME_MS

    _pending: bytearray = field(default_factory=bytearray, repr=False)
    _in_turn: bool = False
    _speech_ms: int = 0
    _turn_ms: int = 0
    _silence_run_ms: int = 0

    @property
    def frame_bytes(self) -> int:
        return self.sample_rate_hz * self.frame_ms // 1000 * BYTES_PER_SAMPLE

    @property
    def in_turn(self) -> bool:
        return self._in_turn

    def feed(self, pcm16: bytes) -> bool:
        """True when at least one end of speech was detected in this audio:
        the caller should commit the provider's input buffer now."""
        self._pending.extend(pcm16)
        size = self.frame_bytes
        ended = False
        while len(self._pending) >= size:
            frame = bytes(self._pending[:size])
            del self._pending[:size]
            if self._process_frame(frame):
                ended = True
        return ended

    def reset(self) -> None:
        self._in_turn = False
        self._speech_ms = 0
        self._turn_ms = 0
        self._silence_run_ms = 0

    def _end_turn(self) -> bool:
        long_enough = self._speech_ms >= self.min_speech_ms
        self.reset()
        return long_enough

    def _process_frame(self, frame: bytes) -> bool:
        loud = frame_rms(frame) >= self.rms_threshold
        if not self._in_turn:
            if not loud:
                return False
            self._in_turn = True

        self._turn_ms += self.frame_ms
        if loud:
            self._speech_ms += self.frame_ms
            self._silence_run_ms = 0
        else:
            self._silence_run_ms += self.frame_ms
            if self._silence_run_ms >= self.silence_ms:
                return self._end_turn()

        if self.max_turn_ms is not None and self._turn_ms >= self.max_turn_ms:
            return self._end_turn()
        return False
