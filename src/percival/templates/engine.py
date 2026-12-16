"""The mapping engine -- specs/output-templates: Template-mapped output
generation, Explicit unmapped-field reporting, Per-field provenance; design.md
D8.

Given a template (templates/spec.py) and a consultation's canonical
extraction (plus, for note-bound fields, its note), produce the document in
exactly the template's shape:

1. Deterministic first. Every field with an `x-percival-source` is copied
   from the extraction (templates/canonical.py) with the spans of the facts
   it copies -- no model call. Facts flagged needs_review are left out unless
   the template accepts low-confidence values.
2. Mapper for the rest. The remaining fields go to the mapper model
   (llm.templates) in groups of at most MAX_FIELDS_PER_CALL, grouped by
   top-level section, answering in the fixed FieldAnswers schema
   (templates/mapper.py). The mapper sees facts, never the transcript.
3. Validation gate. Each value is parsed, checked against the field's own
   JSON Schema and formatting rules, and must cite at least one existing
   fact (a value citing nothing real is a fabrication risk, never stored).
   Fields that fail get one guided retry with the validator's messages, for
   those fields only; still failing, they are left empty as `invalid`.
4. No fabrication. Provenance is derived from the cited facts' spans. A value
   whose every supporting fact is flagged needs_review is left empty as
   `low_confidence` unless the template opts in (accept_low_confidence).
5. Assembly. Empty fields take the schema's empty value (null when nullable,
   ""/[] when valid, absent when optional and neither); the whole document
   is validated against the template's schema once more. A required field
   with no valid empty value that stays empty fails the generation
   (TemplateUnfillableError) -- a malformed document is never returned.

Every empty field is listed in `unmapped` with its reason; nothing here logs
or raises with a value (field and fact paths and codes only).
"""

import asyncio
import copy
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from typing import Any, Literal

from percival.errors import PercivalError
from percival.extraction.schema import ClinicalExtraction, FactRef, iter_facts
from percival.llm.base import LLMProvider, LLMProviderError, LLMResult, LLMUsage
from percival.llm.prompts import PromptRef
from percival.templates.canonical import Match, canonical_root, match_source
from percival.templates.formatting import (
    DEFAULT_JOIN,
    date_violations,
    format_date,
    number,
    same_unit,
    value_text,
)
from percival.templates.mapper import (
    CORRECT_PROMPT,
    MAP_PROMPT,
    FieldAnswer,
    FieldAnswers,
    negated_paths,
    render_corrections,
    render_facts,
    render_fields,
)
from percival.templates.schema import (
    DiscardReason,
    FieldCitation,
    FieldProvenance,
    FieldSource,
    OutputDiscardedCitation,
    ReviewReason,
    UnmappedField,
    UnmappedReason,
)
from percival.templates.spec import FieldSpec, TemplateSpec, order_value
from percival.text.folding import fold
from percival.text.spanish_numbers import digit_numbers, numbers_in_text

MAX_FIELDS_PER_CALL = 12
MAX_CONCURRENT_CALLS = 4
_NUMBER_TOLERANCE = 1e-6
_FACT_PATH = re.compile(r"^[a-z_]+(\[\d+\])*(\.[a-z_]+(\[\d+\])*)*$")
_PATH_NAME = re.compile(r"[a-z_]+")
# Numbers written with digits not right after a letter ("B12", "SpO2" are names).
_NUMBER_IN_TEXT = re.compile(r"(?<![a-z0-9])\d+(?:[.,]\d+)*")

ModelStatus = Literal["not_needed", "used", "skipped_no_facts", "unavailable"]


class _Empty:
    def __repr__(self) -> str:
        return "EMPTY"


EMPTY: Any = _Empty()
_OMIT: Any = object()


class TemplateGenerationError(PercivalError):
    status_code = 422
    code = "template_generation_failed"


class TemplateUnfillableError(TemplateGenerationError):
    """Required fields with no valid empty value stayed empty (registration
    warned about them): the document cannot be produced."""

    code = "template_required_field_unfilled"

    def __init__(self, paths: Sequence[str]) -> None:
        super().__init__(
            "The output cannot be produced: required field(s) "
            f"{', '.join(paths)} have no value in this consultation and no valid empty value "
            "in the template.",
            details={"fields": list(paths)},
        )
        self.paths = list(paths)


class TemplateDocumentInvalidError(TemplateGenerationError):
    code = "template_document_invalid"


# --- inputs and outputs -----------------------------------------------------------------


@dataclass(frozen=True)
class NoteSectionInput:
    key: str
    content: str
    cited: tuple[FieldCitation, ...] = ()


@dataclass(frozen=True)
class NoteInput:
    note_id: str
    version: int
    sections: tuple[NoteSectionInput, ...]


@dataclass(frozen=True)
class TemplateMeta:
    name: str
    version: int
    locale: str
    description: str = ""
    accept_low_confidence: bool = False


@dataclass(frozen=True)
class MappingInput:
    clinical: ClinicalExtraction
    consultation_time: datetime
    note: NoteInput | None = None


@dataclass(frozen=True)
class MappingOutcome:
    document: dict[str, Any]
    unmapped: list[UnmappedField]
    provenance: list[FieldProvenance]
    discarded: list[OutputDiscardedCitation]
    llm_results: list[LLMResult[FieldAnswers]]
    model_status: ModelStatus
    model_error_code: str | None = None
    note_used: bool = False
    # Set by the built-ins, whose provenance is per section / per fact.
    filled: int | None = None

    @property
    def filled_count(self) -> int:
        """Filled fields (scalars outside lists, and lists), not counting the
        per-item entries of bound lists."""
        if self.filled is not None:
            return self.filled
        return sum(1 for p in self.provenance if "[" not in p.path)

    @property
    def needs_review_count(self) -> int:
        return sum(1 for p in self.provenance if p.needs_review)


@dataclass(frozen=True)
class LLMTotals:
    """The mapper calls of one output, summed (stored on the output row)."""

    provider: str | None
    model: str | None
    requested_model: str | None
    profile_key: str | None
    prompt: PromptRef | None
    usage: LLMUsage
    cost_usd: float | None
    latency_seconds: float | None
    attempts: int
    calls: int


def llm_totals(results: Sequence[LLMResult[Any]]) -> LLMTotals:
    if not results:
        return LLMTotals(None, None, None, None, None, LLMUsage(), None, None, 0, 0)
    first = results[0]
    usage = LLMUsage()
    for result in results:
        usage = usage + result.usage
    return LLMTotals(
        provider=first.provider,
        model=first.model,
        requested_model=first.requested_model,
        profile_key=first.profile_key,
        prompt=first.prompt,
        usage=usage,
        cost_usd=sum(r.cost_usd for r in results),
        latency_seconds=sum(r.latency_seconds for r in results),
        attempts=sum(r.attempts for r in results),
        calls=len(results),
    )


# --- slot results ---------------------------------------------------------------------


@dataclass
class _Result:
    path: str
    source: FieldSource
    value: Any = EMPTY
    refs: list[FactRef] = field(default_factory=list)
    reason: UnmappedReason | None = None
    detail: str | None = None
    review: list[ReviewReason] = field(default_factory=list)
    binding: str | None = None
    citations: list[FieldCitation] | None = None  # set when not built from refs (note sections)
    items_provenance: list[FieldProvenance] = field(default_factory=list)
    items_unmapped: list[UnmappedField] = field(default_factory=list)


@dataclass
class _Retry:
    messages: list[str]
    detail: str
    previous: str


def _empty(
    path: str,
    source: FieldSource,
    reason: UnmappedReason,
    detail: str | None = None,
    binding: str | None = None,
) -> _Result:
    return _Result(path=path, source=source, reason=reason, detail=detail, binding=binding)


def _citation(ref: FactRef) -> FieldCitation:
    return FieldCitation(path=ref.path, spans=list(ref.spans), needs_review=ref.fact.needs_review)


def _provenance(result: _Result, path: str | None = None) -> FieldProvenance:
    citations = (
        result.citations if result.citations is not None else [_citation(r) for r in result.refs]
    )
    spans: list[str] = []
    for citation in citations:
        spans.extend(s for s in citation.spans if s not in spans)
    review = list(result.review)
    if any(c.needs_review for c in citations) and "fact_needs_review" not in review:
        review.insert(0, "fact_needs_review")
    return FieldProvenance(
        path=path or result.path,
        source=result.source,
        binding=result.binding,
        cited_facts=citations,
        spans=spans,
        needs_review=bool(review),
        review_reasons=review,
    )


def _all_low(refs: Sequence[FactRef]) -> bool:
    return bool(refs) and all(ref.fact.needs_review for ref in refs)


def _schema_errors(spec: TemplateSpec, slot: FieldSpec, value: Any) -> list[tuple[str, str]]:
    """(validator keyword, message) for every violation of the field's own
    schema. Messages quote the value: they go to the mapper, never to logs."""
    validator = spec.validator(slot.schema)
    return [(str(error.validator), error.message) for error in validator.iter_errors(value)]


def _first_detail(errors: Sequence[tuple[str, str]], date_bad: Sequence[str]) -> str:
    if errors:
        return f"schema:{errors[0][0]}"
    return "format:date" if date_bad else "invalid"


# --- deterministic bindings -----------------------------------------------------------


def _match_text(match: Match) -> str:
    if match.kind == "item":
        text = ", ".join(value_text(ref.fact.value) for ref in match.facts)
    else:
        text = value_text(match.value)
    if match.negated and (match.kind == "item" or match.path.endswith(".name")):
        return f"niega {text}"
    return text


def _scalar_from_matches(
    slot: FieldSpec, matches: Sequence[Match], accept_low: bool, binding: str | None
) -> _Result:
    """The value of a bound scalar or list-of-strings field from its matches."""
    path = slot.path
    if not matches:
        return _empty(path, "binding", "not_mentioned", binding=binding)
    usable = [m for m in matches if accept_low or not _all_low(m.facts)]
    if not usable:
        return _empty(path, "binding", "low_confidence", binding=binding)
    unit = slot.format.unit if slot.format else None
    if unit:
        in_unit = [m for m in usable if m.kind != "measurement" or same_unit(m.value.unit, unit)]
        if not in_unit:
            return _empty(path, "binding", "ambiguous", "unit_mismatch", binding)
        usable = in_unit

    value: Any
    used: list[Match] = usable
    if slot.kind in ("string", "array"):
        texts = [_match_text(m) for m in usable]
        texts = [t for t in texts if t]
        if not texts:
            return _empty(path, "binding", "not_mentioned", binding=binding)
        joiner = slot.format.join if slot.format and slot.format.join is not None else DEFAULT_JOIN
        value = texts if slot.kind == "array" else joiner.join(texts)
    elif slot.kind in ("number", "integer"):
        numbers: list[tuple[Match, float]] = []
        for m in usable:
            if m.kind == "measurement":
                numbers.append((m, m.value.value))
            elif m.kind == "number":
                numbers.append((m, float(m.value)))
        distinct = {round(n, 6) for _, n in numbers}
        if not numbers:
            return _empty(path, "binding", "not_mentioned", binding=binding)
        if len(distinct) > 1:
            return _empty(path, "binding", "ambiguous", "several_values", binding)
        used = [m for m, _ in numbers]
        value = number(numbers[0][1])
    else:  # boolean
        flags = {bool(m.value) for m in usable}
        if len(flags) > 1:
            return _empty(path, "binding", "ambiguous", "several_values", binding)
        value = flags.pop()
    refs: list[FactRef] = []
    for m in used:
        refs.extend(r for r in m.facts if r.path not in {x.path for x in refs})
    return _Result(path=path, source="binding", value=value, refs=refs, binding=binding)


class _Engine:
    def __init__(
        self,
        spec: TemplateSpec,
        meta: TemplateMeta,
        inp: MappingInput,
        *,
        llm: LLMProvider | None,
        unavailable_code: str | None,
        best_effort: bool,
    ) -> None:
        self.spec = spec
        self.meta = meta
        self.inp = inp
        self.llm = llm
        self.unavailable_code = unavailable_code
        self.best_effort = best_effort
        self.facts: dict[str, FactRef] = {ref.path: ref for ref in iter_facts(inp.clinical)}
        self.results: dict[str, _Result] = {}
        self.discarded: list[OutputDiscardedCitation] = []
        self.llm_results: list[LLMResult[FieldAnswers]] = []
        self.model_status: ModelStatus = "not_needed"
        self.model_error_code: str | None = None
        self.note_used = False

    # --- bound fields --------------------------------------------------------------------

    def fill_bound(self, slot: FieldSpec) -> _Result:
        stype = slot.source_type
        assert stype is not None and slot.source is not None
        binding = slot.source
        if stype.session:
            value = format_date(self.inp.consultation_time, slot.format, locale=self.meta.locale)
            return self._checked(
                slot, _Result(path=slot.path, source="session", value=value, binding=binding)
            )
        if stype.note_section:
            return self._checked(slot, self._from_note(slot, stype.note_section, binding))
        matches = match_source(self.inp.clinical, slot.source)
        if slot.is_object_list:
            return self._checked(slot, self._bound_list(slot, matches, binding))
        return self._checked(
            slot, _scalar_from_matches(slot, matches, self.meta.accept_low_confidence, binding)
        )

    def _checked(self, slot: FieldSpec, result: _Result) -> _Result:
        """A deterministic value that breaks the field's own schema (a
        maxLength, a pattern) is left empty as invalid -- never retried."""
        if result.value is EMPTY:
            return result
        errors = _schema_errors(self.spec, slot, result.value)
        date_bad = date_violations(result.value, slot.format) if result.source != "session" else []
        if errors or date_bad:
            return _empty(
                slot.path, result.source, "invalid", _first_detail(errors, date_bad), result.binding
            )
        return result

    def _from_note(self, slot: FieldSpec, key: str, binding: str) -> _Result:
        note = self.inp.note
        if note is None:
            return _empty(slot.path, "note", "not_mentioned", "no_note", binding)
        section = next((s for s in note.sections if s.key == key), None)
        if section is None:
            return _empty(slot.path, "note", "not_mentioned", "no_note_section", binding)
        content = section.content.strip()
        if not content:
            return _empty(slot.path, "note", "not_mentioned", "empty_note_section", binding)
        cited = list(section.cited)
        if cited and all(c.needs_review for c in cited) and not self.meta.accept_low_confidence:
            return _empty(slot.path, "note", "low_confidence", binding=binding)
        self.note_used = True
        return _Result(
            path=slot.path, source="note", value=content, binding=binding, citations=cited
        )

    def _bound_list(self, slot: FieldSpec, matches: Sequence[Match], binding: str) -> _Result:
        items_spec = slot.items
        assert items_spec is not None
        accept_low = self.meta.accept_low_confidence
        items: list[dict[str, Any]] = []
        provenance: list[FieldProvenance] = []
        unmapped: list[UnmappedField] = []
        refs: list[FactRef] = []
        dropped_low = 0
        for match in matches:
            base: object = match.value if match.kind == "item" else match.facts[0].fact
            item: dict[str, Any] = {}
            props: list[tuple[FieldSpec, _Result]] = []
            missing: _Result | None = None
            for prop in items_spec.properties:
                assert prop.source is not None
                sub = match_source(
                    base, prop.source, base_path=match.path, base_negated=match.negated
                )
                result = _scalar_from_matches(prop, sub, accept_low, prop.source)
                if result.value is not EMPTY:
                    errors = _schema_errors(self.spec, prop, result.value)
                    if errors:
                        result = _empty(
                            prop.path, "binding", "invalid", f"schema:{errors[0][0]}", prop.source
                        )
                if result.value is EMPTY and not prop.has_empty and prop.required:
                    missing = missing or result
                props.append((prop, result))
            filled = [r for _, r in props if r.value is not EMPTY]
            if not filled or missing is not None:
                # The entry is left out of the list: nothing usable, or a
                # required property the consultation does not give.
                if missing is not None:
                    reason: UnmappedReason = missing.reason or "not_mentioned"
                elif any(r.reason == "low_confidence" for _, r in props):
                    reason = "low_confidence"
                else:
                    reason = "not_mentioned"
                dropped_low += 1 if reason == "low_confidence" else 0
                unmapped.append(
                    UnmappedField(
                        path=f"{slot.path}[]",
                        reason=reason,
                        source="binding",
                        detail=f"entry:{match.path}",
                    )
                )
                continue
            index = len(items)
            for prop, result in props:
                item_path = f"{slot.path}[{index}].{prop.name}"
                if result.value is EMPTY:
                    if prop.has_empty:
                        item[prop.name] = copy.deepcopy(prop.empty)
                    unmapped.append(
                        UnmappedField(
                            path=item_path,
                            reason=result.reason or "not_mentioned",
                            source="binding",
                            detail=result.detail,
                        )
                    )
                    continue
                item[prop.name] = result.value
                provenance.append(_provenance(result, item_path))
                refs.extend(r for r in result.refs if r.path not in {x.path for x in refs})
            items.append(item)
        if not items:
            list_reason: UnmappedReason = "low_confidence" if dropped_low else "not_mentioned"
            empty = _empty(slot.path, "binding", list_reason, binding=binding)
            empty.items_unmapped = [u for u in unmapped if u.path != f"{slot.path}[]"]
            return empty
        return _Result(
            path=slot.path,
            source="binding",
            value=items,
            refs=refs,
            binding=binding,
            items_provenance=provenance,
            items_unmapped=unmapped,
        )

    # --- mapper fields -----------------------------------------------------------------

    async def fill_with_model(self, slots: Sequence[FieldSpec], timeout: float | None) -> None:
        if not slots:
            return
        if not self.facts:
            self.model_status = "skipped_no_facts"
            for slot in slots:
                self.results[slot.path] = _empty(slot.path, "model", "not_mentioned", "no_facts")
            return
        if self.llm is None:
            self._unavailable(slots, self.unavailable_code or "llm_unavailable")
            return
        try:
            async with asyncio.timeout(timeout):
                await self._run_model(self.llm, slots)
            self.model_status = "used"
        except (LLMProviderError, TimeoutError) as exc:
            if not self.best_effort:
                raise
            code = exc.code if isinstance(exc, LLMProviderError) else "templates_timeout"
            self.llm_results = []
            self._unavailable(slots, code)

    def _unavailable(self, slots: Sequence[FieldSpec], code: str) -> None:
        self.model_status = "unavailable"
        self.model_error_code = code
        for slot in slots:
            self.results[slot.path] = _empty(slot.path, "model", "model_unavailable", code)

    async def _run_model(self, llm: LLMProvider, slots: Sequence[FieldSpec]) -> None:
        facts_text = render_facts(self.facts.values(), negated=negated_paths(self.inp.clinical))
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_CALLS)

        async def call(
            prompt: PromptRef, group: Sequence[FieldSpec], corrections: str | None
        ) -> LLMResult[FieldAnswers]:
            variables: dict[str, Any] = {
                "locale": self.meta.locale,
                "template_name": self.meta.name,
                "template_description": self.meta.description or "(sin descripción)",
                "fields": render_fields(group),
                "facts": facts_text,
            }
            if corrections is not None:
                variables["corrections"] = corrections
            async with semaphore:
                return await llm.complete_structured(
                    prompt=prompt, variables=variables, schema=FieldAnswers
                )

        groups = group_slots(slots)
        first = await asyncio.gather(*(call(MAP_PROMPT, g, None) for g in groups))
        self.llm_results.extend(first)
        answers = _answers_by_path(first)
        retry: dict[str, _Retry] = {}
        for slot in slots:
            outcome = self._judge(slot, answers.get(slot.path))
            if isinstance(outcome, _Retry):
                retry[slot.path] = outcome
            else:
                self.results[slot.path] = outcome
        if not retry:
            return

        pending = [s for s in slots if s.path in retry]
        retry_groups = group_slots(pending)
        second = await asyncio.gather(
            *(
                call(
                    CORRECT_PROMPT,
                    g,
                    render_corrections(
                        g,
                        {s.path: retry[s.path].messages for s in g},
                        {s.path: retry[s.path].previous for s in g if retry[s.path].previous},
                    ),
                )
                for g in retry_groups
            )
        )
        self.llm_results.extend(second)
        answers = _answers_by_path(second)
        for slot in pending:
            outcome = self._judge(slot, answers.get(slot.path))
            if isinstance(outcome, _Retry):
                outcome = _empty(slot.path, "model", "invalid", outcome.detail)
            self.results[slot.path] = outcome

    def _judge(self, slot: FieldSpec, answer: FieldAnswer | None) -> _Result | _Retry:
        path = slot.path
        if answer is None:
            return _Retry(["no se devolvió una entrada para este campo"], "missing_answer", "")
        if answer.status == "not_mentioned":
            return _empty(path, "model", "not_mentioned")
        if answer.status == "ambiguous":
            return _empty(path, "model", "ambiguous")
        raw = answer.value_json.strip()
        if not raw:
            return _empty(path, "model", "not_mentioned", "empty_value")
        try:
            value = json.loads(raw)
        except ValueError:
            return _Retry(
                ["value_json no es JSON válido (un texto debe ir entre comillas)"],
                "unparseable_value",
                raw,
            )
        if isinstance(value, str):
            value = value.strip()
        if value is None or value == "" or value == [] or value == {}:
            return _empty(path, "model", "not_mentioned", "empty_value")
        refs, rejected = resolve_citations(answer.cited_fact_paths, self.facts)
        if not refs:
            return _Retry(
                [
                    "ninguna de las rutas citadas existe en la lista de hechos; cita los hechos "
                    'de los que proviene el valor o usa "not_mentioned"'
                ],
                "no_valid_citation",
                raw,
            )
        errors = _schema_errors(self.spec, slot, value)
        date_bad = date_violations(value, slot.format)
        if errors or date_bad:
            return _Retry(
                [message for _, message in errors] + list(date_bad),
                _first_detail(errors, date_bad),
                raw,
            )
        if _all_low(refs) and not self.meta.accept_low_confidence:
            return _empty(path, "model", "low_confidence")
        review: list[ReviewReason] = []
        if _unsupported_numbers(value, refs):
            review.append("number_not_in_cited_facts")
        if rejected:
            review.append("citations_discarded")
            self.discarded.extend(
                OutputDiscardedCitation(field=path, path=p, reason=r) for p, r in rejected
            )
        return _Result(path=path, source="model", value=value, refs=refs, review=review)

    # --- assembly ------------------------------------------------------------------------

    def assemble(self) -> dict[str, Any]:
        missing: list[str] = []
        values = {p: r.value for p, r in self.results.items() if r.value is not EMPTY}
        document = _build(self.spec.root, values, missing)
        if missing:
            raise TemplateUnfillableError(missing)
        errors = list(self.spec.validator().iter_errors(document))
        if not errors:
            return self._ordered(document)
        # A value that passed its own field's check but breaks the document
        # (e.g. uniqueItems across a list): left empty as invalid, once.
        broken: dict[str, str] = {}
        for error in errors:
            slot = _slot_at(self.spec.root, list(error.absolute_path))
            if slot is None or slot.path not in values:
                location = "/".join(str(p) for p in error.absolute_path) or "root"
                raise TemplateDocumentInvalidError(
                    "The assembled document does not validate against the template "
                    f"({error.validator} at {location})."
                )
            broken.setdefault(slot.path, f"document:{error.validator}")
        for path, detail in broken.items():
            source = self.results[path].source
            self.results[path] = _empty(path, source, "invalid", detail, self.results[path].binding)
        values = {p: r.value for p, r in self.results.items() if r.value is not EMPTY}
        document = _build(self.spec.root, values, missing)
        if missing:
            raise TemplateUnfillableError(missing)
        remaining = list(self.spec.validator().iter_errors(document))
        if remaining:
            raise TemplateDocumentInvalidError(
                "The assembled document does not validate against the template "
                f"({remaining[0].validator})."
            )
        return self._ordered(document)

    def _ordered(self, document: dict[str, Any]) -> dict[str, Any]:
        """Keys in the schema's property order, list items included: _build
        walks the schema in order, but a list value is whatever the
        extraction or the mapper produced (WP6)."""
        ordered: dict[str, Any] = order_value(self.spec.root, document)
        return ordered

    def outcome(self, document: dict[str, Any]) -> MappingOutcome:
        unmapped: list[UnmappedField] = []
        provenance: list[FieldProvenance] = []
        for slot in self.spec.slots():
            result = self.results.get(slot.path)
            if result is None:  # pragma: no cover -- every slot gets a result
                continue
            if result.value is EMPTY:
                unmapped.append(
                    UnmappedField(
                        path=slot.path,
                        reason=result.reason or "not_mentioned",
                        source=result.source,
                        detail=result.detail,
                    )
                )
            else:
                provenance.append(_provenance(result))
                provenance.extend(result.items_provenance)
            unmapped.extend(result.items_unmapped)
        return MappingOutcome(
            document=document,
            unmapped=unmapped,
            provenance=provenance,
            discarded=list(self.discarded),
            llm_results=list(self.llm_results),
            model_status=self.model_status,
            model_error_code=self.model_error_code,
            note_used=self.note_used,
        )


def _build(spec: FieldSpec, values: Mapping[str, Any], missing: list[str]) -> Any:
    if spec.kind == "object":
        out: dict[str, Any] = {}
        for prop in spec.properties:
            value = _build(prop, values, missing)
            if value is not _OMIT:
                out[prop.name] = value
        return out
    if spec.path in values:
        return values[spec.path]
    if spec.has_empty:
        return copy.deepcopy(spec.empty)
    if spec.required:
        missing.append(spec.path)
    return _OMIT


def _slot_at(root: FieldSpec, location: Sequence[object]) -> FieldSpec | None:
    """The slot (scalar or list) an instance location falls in."""
    node = root
    for part in location:
        if node.kind != "object":
            return node
        if not isinstance(part, str):
            return None
        child = next((p for p in node.properties if p.name == part), None)
        if child is None:
            return None
        node = child
    return node if node.kind != "object" else None


def group_slots(slots: Sequence[FieldSpec]) -> list[list[FieldSpec]]:
    """Mapper calls: fields grouped by top-level section, small groups
    merged, at most MAX_FIELDS_PER_CALL fields per call."""
    sections: dict[str, list[FieldSpec]] = {}
    for slot in slots:
        sections.setdefault(slot.path.split(".", 1)[0] if "." in slot.path else "", []).append(slot)
    groups: list[list[FieldSpec]] = []
    current: list[FieldSpec] = []
    for members in sections.values():
        for start in range(0, len(members), MAX_FIELDS_PER_CALL):
            chunk = members[start : start + MAX_FIELDS_PER_CALL]
            if current and len(current) + len(chunk) > MAX_FIELDS_PER_CALL:
                groups.append(current)
                current = []
            current.extend(chunk)
    if current:
        groups.append(current)
    return groups


def _clean_path(raw: str) -> str:
    return raw.strip().strip("`'\"«»").strip()


def _answers_by_path(results: Sequence[LLMResult[FieldAnswers]]) -> dict[str, FieldAnswer]:
    found: dict[str, FieldAnswer] = {}
    for result in results:
        for answer in result.output.fields:
            found.setdefault(_clean_path(answer.field_path), answer)
    return found


@cache
def _canonical_names() -> frozenset[str]:
    names: set[str] = {"value", "unit", "systolic", "diastolic"}
    pending = [canonical_root()]
    while pending:
        node = pending.pop()
        for name, child in node.children.items():
            names.add(name)
            pending.append(child)
    return frozenset(names)


def resolve_citations(
    cited: Sequence[str], facts: Mapping[str, FactRef]
) -> tuple[list[FactRef], list[tuple[str | None, DiscardReason]]]:
    """(facts in citation order, discarded (path, reason)). A path naming an
    item or section ("allergies[0]") stands for every fact under it;
    "<fact>.value" is read as "<fact>"."""
    found: dict[str, FactRef] = {}
    rejected: list[tuple[str | None, DiscardReason]] = []
    for raw in cited:
        path = _clean_path(raw)
        if path.endswith(".value") and path[: -len(".value")] in facts:
            path = path[: -len(".value")]
        if path in facts:
            found.setdefault(path, facts[path])
            continue
        nested = [
            ref
            for key, ref in facts.items()
            if path and (key.startswith(f"{path}.") or key.startswith(f"{path}["))
        ]
        if nested:
            for ref in nested:
                found.setdefault(ref.path, ref)
            continue
        names = _PATH_NAME.findall(path)
        if _FACT_PATH.match(path) and all(n in _canonical_names() for n in names):
            rejected.append((path, "unknown_fact_path"))
        else:
            rejected.append((None, "malformed_fact_path"))
    return list(found.values()), rejected


def _numbers_in_value(value: Any) -> list[float]:
    found: list[float] = []
    if isinstance(value, bool):
        return found
    if isinstance(value, int | float):
        return [float(value)]
    if isinstance(value, str):
        for match in _NUMBER_IN_TEXT.findall(fold(value)):
            found.extend(digit_numbers(match))
        return found
    if isinstance(value, list):
        for item in value:
            found.extend(_numbers_in_value(item))
    elif isinstance(value, dict):
        for item in value.values():
            found.extend(_numbers_in_value(item))
    return found


def _unsupported_numbers(value: Any, refs: Sequence[FactRef]) -> list[float]:
    available = [n for ref in refs for n in numbers_in_text(fold(value_text(ref.fact.value)))]
    return [
        n
        for n in _numbers_in_value(value)
        if not any(abs(n - a) < _NUMBER_TOLERANCE for a in available)
    ]


# --- entry point ------------------------------------------------------------------------


async def map_template(
    spec: TemplateSpec,
    meta: TemplateMeta,
    inp: MappingInput,
    *,
    llm: LLMProvider | None,
    timeout_seconds: float | None = None,
    best_effort: bool = False,
    unavailable_code: str | None = None,
) -> MappingOutcome:
    """Fills `spec` from `inp`.

    `llm` serves the fields without a binding; None means no model may be
    called -- allowed only with best_effort (dry-run), where those fields are
    reported `model_unavailable` (with `unavailable_code`), as they are when
    the provider fails. Without best_effort a provider failure propagates
    (the stage retries or fails the output)."""
    if llm is None and not best_effort and spec.model_slots:
        raise ValueError("a template with mapper fields needs an LLM unless best_effort")
    engine = _Engine(
        spec, meta, inp, llm=llm, unavailable_code=unavailable_code, best_effort=best_effort
    )
    for slot in spec.bound_slots:
        engine.results[slot.path] = engine.fill_bound(slot)
    await engine.fill_with_model(spec.model_slots, timeout_seconds)
    document = engine.assemble()
    return engine.outcome(document)
