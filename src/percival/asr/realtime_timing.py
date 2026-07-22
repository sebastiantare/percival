"""Pure timestamp bookkeeping for the OpenAI realtime bridge -- separated
from the live WebSocket I/O (asr/openai_realtime.py) so the turn-boundary
math is unit-testable without a network connection, mirroring
ingestion/streaming.py's split of pure protocol logic from the WS handler.

The realtime transcription API doesn't give per-segment start/end
timestamps for the whisper-1/gpt-4o-mini-transcribe models used here (only
the separate `gpt-4o-transcribe-diarize` model emits explicit `.segment`
events with speaker timing, which this bridge doesn't use) -- so segment
boundaries are approximated from our own count of seconds of audio
appended, bracketed by `input_audio_buffer.committed` events (the
VAD-detected turn boundary). This is coarser than the batch path's
provider-native timestamps -- documented here rather than silently
presented as equally precise."""

from dataclasses import dataclass

BYTES_PER_SAMPLE = 2  # 16-bit PCM
SAMPLE_RATE_HZ = 24000


def seconds_for_pcm16_bytes(byte_count: int) -> float:
    return byte_count / BYTES_PER_SAMPLE / SAMPLE_RATE_HZ


@dataclass
class TurnBoundaryTracker:
    """One instance per streaming session."""

    seconds_sent: float = 0.0
    _last_commit_seconds: float = 0.0

    def append(self, pcm16_bytes: bytes) -> None:
        self.seconds_sent += seconds_for_pcm16_bytes(len(pcm16_bytes))

    def commit(self) -> tuple[float, float]:
        """Call when input_audio_buffer.committed fires. Returns the
        (start, end) span in seconds of the turn that just closed."""
        start = self._last_commit_seconds
        end = self.seconds_sent
        self._last_commit_seconds = end
        return start, end
