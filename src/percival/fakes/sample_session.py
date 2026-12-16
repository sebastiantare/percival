"""The sample session template dry-runs render against -- SCRIPTED CONTENT,
NOT A RECORDING AND NOT MODEL OUTPUT. specs/output-templates: Template
versioning and dry-run ("renders a template against a sample/synthetic
session").

Built in memory, never stored: the bundled synthetic consultation
(fakes/consultation.py) as transcript segments with synthetic ids
("sample-seg-00" ...), its extraction assembled by the real extraction
assembly (grounding and review flags included -- segment 3 is low-confidence
on purpose, and one diagnosis has a confidence below the review threshold),
and a SOAP note assembled by the real note assembly from the scripted note
answer (fakes/llm_scripts.py). No model is called to build it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache

from percival.asr.confidence import confidence_from_avg_logprob
from percival.config import get_settings
from percival.extraction.assembly import assemble_extraction
from percival.extraction.draft import ExtractionDraft
from percival.extraction.grounding import CitedSegment
from percival.extraction.schema import ClinicalExtraction, iter_facts
from percival.fakes.consultation import LOCALE, SEGMENTS, ScriptedSegment, build_extraction_draft
from percival.locale.packs import load_locale_pack
from percival.notes.assembly import AssembledNote, assemble_note
from percival.notes.draft import (
    NOTE_PROMPT,
    build_draft_schema,
    negated_paths,
    parse_draft,
    render_facts,
)
from percival.notes.lenses import get_lens
from percival.text.folding import fold

SAMPLE_SESSION_ID = "sample-session"
SAMPLE_NOTE_ID = "sample-note"
SAMPLE_LENS = "soap"
# A fixed consultation time, so dry-runs are reproducible: 2 March 2026,
# 11:30 in Santiago.
SAMPLE_CONSULTATION_TIME = datetime(2026, 3, 2, 14, 30, tzinfo=UTC)


@dataclass(frozen=True)
class SampleSegment:
    id: str
    index: int
    text: str
    start_seconds: float
    end_seconds: float
    low_confidence: bool


@dataclass(frozen=True)
class SampleSession:
    session_id: str
    locale: str
    consultation_time: datetime
    segments: tuple[SampleSegment, ...]
    extraction: ClinicalExtraction
    note: AssembledNote
    note_title: str


def _segment(index: int, scripted: ScriptedSegment) -> SampleSegment:
    _, low = confidence_from_avg_logprob(scripted.avg_logprob)
    return SampleSegment(
        id=f"sample-seg-{index:02d}",
        index=index,
        text=scripted.text,
        start_seconds=scripted.start_seconds,
        end_seconds=scripted.end_seconds,
        low_confidence=low,
    )


def _note(clinical: ClinicalExtraction) -> AssembledNote:
    from percival.fakes.llm_scripts import scripted_note
    from percival.llm.fake_provider import FakeCall

    lens = get_lens(SAMPLE_LENS)
    schema = build_draft_schema(lens)
    facts = render_facts(iter_facts(clinical), negated=negated_paths(clinical))
    call = FakeCall(
        prompt=NOTE_PROMPT,
        variables={"facts": facts},
        schema=schema,
        system="",
        user="",
        attempt=1,
    )
    answer = scripted_note(call)
    parsed = parse_draft(schema.model_validate(answer), lens)
    return assemble_note(lens, parsed, clinical)


@cache
def sample_session() -> SampleSession:
    segments = tuple(_segment(i, s) for i, s in enumerate(SEGMENTS))

    def cite(quote: str) -> list[int]:
        needle = fold(quote)
        return [s.index for s in segments if needle in fold(s.text)]

    draft = ExtractionDraft.model_validate(build_extraction_draft(cite))
    assembled = assemble_extraction(
        draft,
        [
            CitedSegment(id=s.id, index=s.index, text=s.text, low_confidence=s.low_confidence)
            for s in segments
        ],
        review_threshold=get_settings().extraction_review_confidence_threshold,
        locale_pack=load_locale_pack(LOCALE).pack,
    )
    note = _note(assembled.extraction)
    return SampleSession(
        session_id=SAMPLE_SESSION_ID,
        locale=LOCALE,
        consultation_time=SAMPLE_CONSULTATION_TIME,
        segments=segments,
        extraction=assembled.extraction,
        note=note,
        note_title=note.title,
    )
