"""Shared low_confidence heuristic -- specs/audio-ingestion: segments with
confidence below a configurable threshold SHALL be flagged low_confidence.
Used by both the batch (openai_provider.py, per-segment avg_logprob) and
realtime (openai_realtime.py, averaged per-token logprobs) paths so the
threshold and confidence-proxy mapping don't drift between them."""

# Below this average log-probability, segments are typically garbled or
# hallucinated (OpenAI/whisper.cpp community heuristic; no official
# threshold is published). Flagging rather than dropping -- low_confidence
# segments still surface, for human review, not silent loss.
LOW_CONFIDENCE_AVG_LOGPROB = -1.0


def confidence_from_avg_logprob(avg_logprob: float | None) -> tuple[float | None, bool]:
    """Returns (confidence, low_confidence). confidence is a rough (0, 1]
    proxy purely for display -- not a calibrated probability -- derived
    from a log-probability (<= 0); None when no logprob signal exists at
    all (kept optional rather than defaulted to 1.0, which would silently
    imply confidence where the provider gave none)."""
    if avg_logprob is None:
        return None, False
    confidence = min(1.0, max(0.0, 1.0 + avg_logprob))
    low_confidence = avg_logprob < LOW_CONFIDENCE_AVG_LOGPROB
    return confidence, low_confidence
