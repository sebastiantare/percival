"""Pure turn bookkeeping for the realtime bridge -- separated from the live
WebSocket I/O (asr/openai_realtime.py) so it is unit-testable without a
network connection, mirroring ingestion/streaming.py's split of pure
protocol logic from the WS handler.

Timing: realtime transcription returns no per-segment timestamps (no
realtime profile in the catalog declares any), so segment boundaries come
from our own count of seconds of audio appended, bracketed by committed
turns -- server-VAD commits (`input_audio_buffer.committed`) or the
bridge's own commits for client_commit profiles. Transcripts built this way
record timing_source = "audio_clock": coarser than provider-native
timestamps, and labelled as such rather than presented as equally precise.

Ordering: transcription-completed events for different turns can arrive out
of order. TurnSequencer matches them to their turn by item_id and releases
final segments in the order the turns were committed.
"""

import logging
from collections import deque
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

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
        """Call when a turn closes. Returns the (start, end) span in seconds
        of the turn that just closed."""
        start = self._last_commit_seconds
        end = self.seconds_sent
        self._last_commit_seconds = end
        return start, end

    def reopen_from(self, seconds: float) -> None:
        """Undo the most recent commit() when the provider rejected it: the
        next turn starts back at `seconds` (that commit's start)."""
        self._last_commit_seconds = seconds


# How many finished turns may wait behind one unfinished earlier turn before
# that turn is given up on (its result, if it ever arrives, is then released
# late instead of holding every later segment back for the whole session).
DEFAULT_MAX_HELD = 8


@dataclass
class TurnSequencer[T]:
    """One instance per streaming session. committed() registers a turn and
    its audio span; completed()/failed() resolve it and return every result
    that is now releasable, in commit order."""

    max_held: int = DEFAULT_MAX_HELD
    _order: deque[str] = field(default_factory=deque)
    _spans: dict[str, tuple[float, float]] = field(default_factory=dict)
    _results: dict[str, T | None] = field(default_factory=dict)

    def committed(self, item_id: str, span: tuple[float, float]) -> None:
        self._order.append(item_id)
        self._spans[item_id] = span

    def span(self, item_id: str) -> tuple[float, float]:
        """The turn's audio span; (0.0, 0.0) for an item whose commit was
        never seen."""
        return self._spans.get(item_id, (0.0, 0.0))

    def completed(self, item_id: str, result: T) -> list[T]:
        if item_id not in self._order:
            # Commit never seen, or given up on earlier: release right away.
            self._spans.pop(item_id, None)
            return [result]
        self._results[item_id] = result
        return self._release()

    def failed(self, item_id: str) -> list[T]:
        if item_id not in self._order:
            self._spans.pop(item_id, None)
            return []
        self._results[item_id] = None
        return self._release()

    def drain(self) -> list[T]:
        """End of session: everything finished, in order, skipping turns
        that never completed."""
        out: list[T] = []
        while self._order:
            item_id = self._order.popleft()
            if item_id not in self._results:
                logger.warning("Realtime turn %s was committed but never transcribed", item_id)
                self._spans.pop(item_id, None)
                continue
            result = self._results.pop(item_id)
            self._spans.pop(item_id, None)
            if result is not None:
                out.append(result)
        return out

    def _release(self) -> list[T]:
        out: list[T] = []
        while self._order:
            head = self._order[0]
            if head not in self._results:
                if len(self._results) <= self.max_held:
                    break
                # Too much is queued behind a turn that hasn't finished; stop
                # waiting for it (keep its span in case it completes late).
                logger.warning(
                    "Realtime turn %s still untranscribed with %d later turns done; "
                    "releasing them without it",
                    head,
                    len(self._results),
                )
                self._order.popleft()
                continue
            self._order.popleft()
            result = self._results.pop(head)
            self._spans.pop(head, None)
            if result is not None:
                out.append(result)
        return out
