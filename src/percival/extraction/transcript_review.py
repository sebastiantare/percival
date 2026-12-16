"""Transcript review -- the passages of a transcript a professional should
confirm before relying on it (specs/clinical-extraction: Transcript review
warnings).

Speech recognition gets some passages wrong, and the models behind
asr.realtime report no per-segment confidence (plan 2026-11-22 V5), so
nothing marks them. The extractor flags a fact taken from such a passage
(`uncertain`), but a passage no fact cites went unnoticed: "Sí, 24 horas" as
the answer to the patient's age reached nobody's attention, because age is
not a field of the clinical model. This step asks the llm.classifier model to
list those passages -- an answer that does not fit its question, words that
make no sense, statements that contradict each other, impossible values --
each with the segments involved, a one-line message for the professional and
the model's confidence.

It runs inside the extraction stage, concurrently with the extractor call
(extraction/jobs.py), and is stored with the extraction version it belongs
to (Extraction.transcript_review; read through GET .../extraction). It never
changes the transcript, the extracted facts or their flags: it is a list of
things to check, not a correction.

Best effort by design: a review that fails, times out or is refused is
stored as `status: "failed"` with an error code and the extraction completes
regardless. Nothing is attempted (and nothing is stored) when the review is
switched off (Settings.transcript_review_enabled) or the llm.classifier role
has no credentials.

A warning's message quotes the transcript (PHI): it is stored and returned by
the API only, never logged, audited or sent in a webhook.

The schema follows the rules of extraction/draft.py: every property required,
nothing nullable, no unions, no defaults.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from percival.config import get_settings
from percival.errors import PercivalError
from percival.extraction.grounding import CitedSegment
from percival.llm.base import LLMResult
from percival.llm.prompts import register_prompt
from percival.llm.registry import get_llm, llm_credentials_configured

logger = logging.getLogger(__name__)

REVIEW_ROLE: Literal["llm.classifier"] = "llm.classifier"

IssueKind = Literal["answer_mismatch", "unintelligible", "contradiction", "implausible_value"]

REVIEW_COMPLETED = "completed"
REVIEW_FAILED = "failed"
TIMEOUT_CODE = "transcript_review_timeout"


class DraftTranscriptIssue(BaseModel):
    """One passage of the transcript that a professional should confirm."""

    cites: list[int] = Field(
        description=(
            "Reference numbers of the transcript segments involved (the [n] labels). "
            "At least one."
        )
    )
    kind: IssueKind = Field(
        description=(
            "answer_mismatch: an answer that does not fit the question it follows. "
            "unintelligible: words that make no sense in context. contradiction: statements "
            "that contradict each other. implausible_value: a number or unit that cannot be "
            "right in context."
        )
    )
    message: str = Field(
        description=(
            "One short sentence in the language of the transcript, addressed to the "
            "professional: what to confirm and why. Never guess what was actually said."
        )
    )
    confidence: float = Field(
        description="Your probability, from 0 to 1, that this passage really needs confirming."
    )


class TranscriptReviewDraft(BaseModel):
    """The passages to confirm. An empty list when the transcript reads coherently."""

    issues: list[DraftTranscriptIssue] = Field(description="In transcript order.")


REVIEW_PROMPT = register_prompt(
    "transcript.review",
    1,
    system="""\
You review the transcript of one medical consultation in Spanish (locale ${locale}). It comes \
from automatic speech recognition, so some passages are misrecognized. The transcript is \
given as numbered segments, one per line: "[n] text". The number in brackets is the \
segment's reference number. Speaker labels are usually missing, and one segment may hold a \
question and its answer.

Report the passages where the transcript itself is unreliable, so that a professional can \
confirm what was actually said:
- answer_mismatch: an answer that does not fit the question it follows (asked for an age, \
the answer is a duration; asked yes or no, the answer is unrelated).
- unintelligible: words or a phrase that make no sense in context and look like a \
recognition error.
- contradiction: a statement that contradicts another statement in the transcript.
- implausible_value: a number or unit that cannot be right in context.

Rules:
1. Cite the segments involved with their reference numbers; for a contradiction, cite both \
sides.
2. Write `message` as one short sentence in the language of the transcript, addressed to \
the professional: what to confirm and why. Quote the doubtful words. Never guess or suggest \
what was actually said.
3. Do not report informal speech, fillers, swearing, incomplete sentences, grammar slips or \
regional words: only passages where a reader would be misled or information is lost. Do not \
report greetings or small talk.
4. `confidence` is your probability that the passage really needs confirming; use it \
honestly. When in doubt, leave the passage out.
""",
    user="Transcript segments:\n${segments}\n\nList the passages to confirm.",
    description=(
        "Transcript review (llm.classifier): transcript segments -> TranscriptReviewDraft "
        "(extraction/transcript_review.py)."
    ),
)


@dataclass(frozen=True)
class TranscriptIssue:
    segment_ids: list[str]
    kind: str
    message: str
    confidence: float

    def to_json(self) -> dict[str, Any]:
        return {
            "segment_ids": self.segment_ids,
            "kind": self.kind,
            "message": self.message,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class AssembledReview:
    issues: list[TranscriptIssue]
    # Warnings the model gave with a confidence below the threshold.
    suppressed_count: int
    # Warnings with no citation that resolves to a segment, or no message.
    invalid_count: int


def assemble_review(
    draft: TranscriptReviewDraft, segments: Sequence[CitedSegment], *, threshold: float
) -> AssembledReview:
    """Resolves the cited reference numbers to segment ids (in transcript
    order, unknown numbers dropped), clamps confidences to [0, 1] and keeps
    the warnings at or above `threshold`, ordered by their first segment."""
    by_index = {segment.index: segment for segment in segments}
    kept: list[tuple[int, TranscriptIssue]] = []
    suppressed = invalid = 0
    for issue in draft.issues:
        cited = sorted({index for index in issue.cites if index in by_index})
        message = " ".join(issue.message.split())
        if not cited or not message:
            invalid += 1
            continue
        confidence = round(min(1.0, max(0.0, issue.confidence)), 4)
        if confidence < threshold:
            suppressed += 1
            continue
        kept.append(
            (
                cited[0],
                TranscriptIssue(
                    segment_ids=[by_index[index].id for index in cited],
                    kind=issue.kind,
                    message=message,
                    confidence=confidence,
                ),
            )
        )
    kept.sort(key=lambda entry: entry[0])
    return AssembledReview(
        issues=[issue for _, issue in kept], suppressed_count=suppressed, invalid_count=invalid
    )


def _stored(
    *,
    status: str,
    threshold: float,
    error_code: str | None = None,
    assembled: AssembledReview | None = None,
    result: LLMResult[TranscriptReviewDraft] | None = None,
) -> dict[str, Any]:
    """The JSON kept in Extraction.transcript_review."""
    usage = result.usage if result is not None else None
    return {
        "status": status,
        "error_code": error_code,
        "confidence_threshold": threshold,
        "issues": [issue.to_json() for issue in assembled.issues] if assembled else [],
        "suppressed_count": assembled.suppressed_count if assembled else 0,
        "provenance": {
            "provider": result.provider if result else None,
            "model": result.model if result else None,
            "requested_model": result.requested_model if result else None,
            "profile_key": result.profile_key if result else None,
            "prompt_name": REVIEW_PROMPT.name,
            "prompt_version": REVIEW_PROMPT.version,
        },
        "usage": {
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
            "cache_read_input_tokens": usage.cache_read_input_tokens if usage else 0,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens if usage else 0,
            "cost_usd": result.cost_usd if result else None,
            "latency_seconds": result.latency_seconds if result else None,
            "llm_attempts": result.attempts if result else 0,
        },
    }


def _error_code(exc: BaseException) -> str:
    if isinstance(exc, TimeoutError):
        return TIMEOUT_CODE
    if isinstance(exc, PercivalError):
        return exc.code
    return type(exc).__name__


async def review_transcript(
    rendered_segments: str,
    segments: Sequence[CitedSegment],
    *,
    locale: str,
    session_id: str,
) -> dict[str, Any] | None:
    """Runs the review and returns what to store with the extraction version,
    or None when nothing was attempted (switched off, or the llm.classifier
    role has no credentials). Never raises: a failure is a stored
    `status: "failed"`."""
    settings = get_settings()
    threshold = settings.transcript_review_confidence_threshold
    if not settings.transcript_review_enabled:
        return None
    try:
        if not llm_credentials_configured(REVIEW_ROLE):
            return None
        async with asyncio.timeout(settings.transcript_review_timeout_seconds):
            result = await get_llm(REVIEW_ROLE).complete_structured(
                prompt=REVIEW_PROMPT,
                variables={"locale": locale, "segments": rendered_segments},
                schema=TranscriptReviewDraft,
            )
        assembled = assemble_review(result.output, segments, threshold=threshold)
    except Exception as exc:  # noqa: BLE001 -- best effort: the extraction must still complete
        code = _error_code(exc)
        # The exception's text may quote the transcript: log its class and code only.
        logger.warning(
            "Transcript review of session %s failed (%s: %s); the extraction continues",
            session_id,
            type(exc).__name__,
            code,
        )
        return _stored(status=REVIEW_FAILED, threshold=threshold, error_code=code)
    return _stored(
        status=REVIEW_COMPLETED, threshold=threshold, assembled=assembled, result=result
    )


def issue_count(stored: dict[str, Any] | None) -> int:
    return len((stored or {}).get("issues") or [])
