"""Model reply -> stored note sections (notes/assembly.py), the facts the note
model is shown (notes/draft.py) and the text/Markdown renderings
(notes/render.py). Pure: no LLM, no database. specs/note-generation:
Section-level provenance, Note export."""

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from percival.extraction.schema import ClinicalExtraction, iter_facts
from percival.notes.assembly import (
    assemble_note,
    is_well_formed_path,
    numbers_written,
    unsupported_numbers,
)
from percival.notes.draft import (
    NEGATED_MARK,
    ParsedNoteDraft,
    ParsedSection,
    negated_paths,
    render_facts,
)
from percival.notes.lenses import get_lens
from percival.notes.render import AddendumView, NoteView, render_markdown, render_text
from percival.notes.schema import NoteSection

SOAP = get_lens("soap")


def _sourced(value: Any, *spans: str, flags: list[str] | None = None) -> dict[str, Any]:
    return {"value": value, "spans": list(spans), "confidence": 0.9, "flags": flags or []}


def _clinical(**overrides: Any) -> ClinicalExtraction:
    data: dict[str, Any] = {
        "chief_complaint": _sourced("dolor de cabeza", "S1"),
        "allergies": [
            {
                "substance": _sourced("penicilina", "S3"),
                "reaction": _sourced("ronchas", "S3", "S4", flags=["needs_review", "uncertain"]),
            }
        ],
        "symptoms": [{"name": _sourced("fiebre", "S2"), "negated": True}],
        "vital_signs": {
            "blood_pressure": [_sourced({"systolic": 128, "diastolic": 84}, "S5")],
            "oxygen_saturation": [_sourced({"value": 98, "unit": "%"}, "S5")],
        },
        "plan": {
            "prescribed_medications": [
                {
                    "name": _sourced("paracetamol", "S6"),
                    "dose": _sourced("500 mg", "S6"),
                    "frequency": _sourced("cada ocho horas", "S7"),
                }
            ]
        },
    }
    data.update(overrides)
    return ClinicalExtraction.model_validate(data)


def _draft(
    title: str = "", title_facts: list[str] | None = None, **sections: ParsedSection
) -> ParsedNoteDraft:
    return ParsedNoteDraft(
        title=title,
        title_facts=title_facts or [],
        sections={s.key: sections.get(s.key, ParsedSection("", [])) for s in SOAP.sections},
    )


def _by_key(sections: list[NoteSection]) -> dict[str, NoteSection]:
    return {s.key: s for s in sections}


def test_section_provenance_is_the_union_of_its_cited_facts_spans() -> None:
    clinical = _clinical()
    note = assemble_note(
        SOAP,
        _draft(
            subjetivo=ParsedSection(
                "Dolor de cabeza. Alergia a penicilina con ronchas.",
                ["chief_complaint", "allergies[0].substance", "allergies[0].reaction"],
            )
        ),
        clinical,
    )
    subjetivo = _by_key(note.sections)["subjetivo"]
    assert subjetivo.provenance_spans == ["S1", "S3", "S4"]  # deduplicated, citation order
    assert [(f.path, f.spans) for f in subjetivo.cited_facts] == [
        ("chief_complaint", ["S1"]),
        ("allergies[0].substance", ["S3"]),
        ("allergies[0].reaction", ["S3", "S4"]),
    ]
    assert subjetivo.authorship == "ai"
    assert [s.key for s in note.sections] == ["subjetivo", "objetivo", "analisis", "plan"]


def test_invented_paths_are_discarded_and_recorded_without_free_text() -> None:
    note = assemble_note(
        SOAP,
        _draft(
            subjetivo=ParsedSection(
                "Dolor de cabeza.",
                ["chief_complaint", "allergies[7].substance", "penicilina con ronchas", "foo.bar"],
            )
        ),
        _clinical(),
    )
    subjetivo = _by_key(note.sections)["subjetivo"]
    assert [f.path for f in subjetivo.cited_facts] == ["chief_complaint"]
    assert [d.model_dump(exclude_none=True) for d in note.discarded] == [
        {"section": "subjetivo", "path": "allergies[7].substance", "reason": "unknown_fact_path"},
        {"section": "subjetivo", "reason": "malformed_fact_path"},
        {"section": "subjetivo", "reason": "malformed_fact_path"},
    ]
    assert "citations_discarded" in subjetivo.review_reasons and subjetivo.needs_review


def test_item_paths_stand_for_their_facts_and_value_suffix_is_tolerated() -> None:
    note = assemble_note(
        SOAP,
        _draft(
            plan=ParsedSection(
                "Paracetamol 500 mg cada 8 horas.", ["plan.prescribed_medications[0]"]
            ),
            objetivo=ParsedSection("PA 128/84 mmHg.", ["vital_signs.blood_pressure[0].value"]),
        ),
        _clinical(),
    )
    sections = _by_key(note.sections)
    assert [f.path for f in sections["plan"].cited_facts] == [
        "plan.prescribed_medications[0].name",
        "plan.prescribed_medications[0].dose",
        "plan.prescribed_medications[0].frequency",
    ]
    assert sections["plan"].provenance_spans == ["S6", "S7"]
    assert [f.path for f in sections["objetivo"].cited_facts] == ["vital_signs.blood_pressure[0]"]
    assert note.discarded == []


def test_a_section_without_any_valid_fact_is_emitted_empty() -> None:
    note = assemble_note(
        SOAP,
        _draft(
            analisis=ParsedSection("Probable migraña con aura.", []),
            objetivo=ParsedSection("Examen físico normal.", ["physical_examination[0]"]),
        ),
        _clinical(),
    )
    sections = _by_key(note.sections)
    for key in ("analisis", "objetivo"):
        assert sections[key].content == ""
        assert sections[key].cited_facts == [] and sections[key].provenance_spans == []
    reasons = {(d.section, d.reason) for d in note.discarded}
    assert ("analisis", "unsupported_content") in reasons
    assert ("objetivo", "unsupported_content") in reasons
    assert ("objetivo", "unknown_fact_path") in reasons


def test_needs_review_facts_surface_on_the_section_and_the_note() -> None:
    note = assemble_note(
        SOAP,
        _draft(
            subjetivo=ParsedSection(
                "Alergia a penicilina con ronchas.",
                ["allergies[0].substance", "allergies[0].reaction"],
            ),
            plan=ParsedSection("Paracetamol 500 mg.", ["plan.prescribed_medications[0]"]),
        ),
        _clinical(),
    )
    sections = _by_key(note.sections)
    subjetivo = sections["subjetivo"]
    assert subjetivo.needs_review and subjetivo.needs_review_count == 1
    assert subjetivo.review_reasons == ["fact_needs_review"]
    assert [f.needs_review for f in subjetivo.cited_facts] == [False, True]
    assert not sections["plan"].needs_review
    assert note.needs_review_count == 1


def test_a_number_no_cited_fact_supports_flags_the_section() -> None:
    clinical = _clinical()
    note = assemble_note(
        SOAP,
        _draft(
            plan=ParsedSection("Paracetamol 1 g cada 6 horas.", ["plan.prescribed_medications[0]"])
        ),
        clinical,
    )
    plan = _by_key(note.sections)["plan"]
    assert plan.review_reasons == ["number_not_in_cited_facts"] and plan.needs_review
    meds = [ref for ref in iter_facts(clinical) if ref.path.startswith("plan.")]
    # Spoken numbers in a fact support digits in the note.
    assert unsupported_numbers("cada 8 horas, 500 mg", meds) == []
    assert unsupported_numbers("cada 6 horas", meds) == [6.0]
    # Names with digits are not quantities; decimals with a comma are one number.
    written = numbers_written("SpO2 98%, vitamina B12, T4 libre, 37,5 °C, 500mg")
    assert written == [98.0, 37.5, 500.0]


def test_title_needs_a_valid_fact_or_falls_back_to_the_lens_title() -> None:
    clinical = _clinical()
    cited = assemble_note(SOAP, _draft("Cefalea.", ["chief_complaint"]), clinical)
    assert cited.title == "Cefalea"  # trailing period dropped

    unsupported = assemble_note(SOAP, _draft("Migraña crónica", ["assessment[0]"]), clinical)
    assert unsupported.title == "Consulta médica — Dolor de cabeza"
    assert {(d.section, d.reason) for d in unsupported.discarded} == {
        ("title", "unknown_fact_path"),
        ("title", "unsupported_content"),
    }

    no_complaint = assemble_note(SOAP, None, _clinical(chief_complaint=None))
    assert no_complaint.title == "Consulta médica"


def test_uncited_facts_are_listed_and_no_draft_means_empty_sections() -> None:
    clinical = _clinical()
    note = assemble_note(
        SOAP, _draft(subjetivo=ParsedSection("Dolor de cabeza.", ["chief_complaint"])), clinical
    )
    assert "chief_complaint" not in note.uncited_facts
    assert "allergies[0].substance" in note.uncited_facts
    assert len(note.uncited_facts) == len(list(iter_facts(clinical))) - 1

    empty = assemble_note(SOAP, None, ClinicalExtraction())
    assert [s.content for s in empty.sections] == ["", "", "", ""]
    assert empty.discarded == [] and empty.uncited_facts == []


def test_well_formed_paths_use_only_extraction_field_names() -> None:
    assert is_well_formed_path("plan.prescribed_medications[0].dose")
    assert is_well_formed_path("vital_signs.blood_pressure[1]")
    assert not is_well_formed_path("penicilina")
    assert not is_well_formed_path("allergies[0].penicilina")
    assert not is_well_formed_path("allergies[0] substance")


def test_facts_shown_to_the_model_carry_values_and_negations() -> None:
    clinical = _clinical()
    text = render_facts(iter_facts(clinical), negated=negated_paths(clinical))
    lines = text.splitlines()
    assert "chief_complaint: dolor de cabeza" in lines
    assert f"symptoms[0].name: fiebre {NEGATED_MARK}" in lines
    assert "vital_signs.blood_pressure[0]: 128/84 mmHg" in lines
    assert "vital_signs.oxygen_saturation[0]: 98 %" in lines
    assert "plan.prescribed_medications[0].dose: 500 mg" in lines
    # Values only: no spans, confidences or flags.
    assert "S1" not in text and "needs_review" not in text and "0.9" not in text


# --- renderings -------------------------------------------------------------------------


def _section(key: str, heading: str, content: str) -> NoteSection:
    return NoteSection(
        key=key,
        heading=heading,
        content=content,
        authorship="ai",
        provenance_spans=["01JABCDEFGHJKMNPQRSTVWXYZ0"] if content else [],
        cited_facts=[],
        needs_review=True,
        needs_review_count=1,
        review_reasons=["fact_needs_review"],
    )


_VIEW = NoteView(
    title="  Cefalea   tensional ",
    sections=[
        _section("subjetivo", "Subjetivo", "Dolor de cabeza de 3 días.  \r\nAlergia a penicilina."),
        _section("objetivo", "Objetivo", ""),
        _section("analisis", "Análisis", "Cefalea tensional."),
    ],
    signed_by="dr-rut-12345678-9",
    signed_at=datetime(2026, 11, 23, 14, 5, tzinfo=UTC),
    addenda=[
        AddendumView(
            sequence=1,
            content="Se corrige: alergia a amoxicilina, no a penicilina.",
            author_ref="dr-rut-12345678-9",
            created_at=datetime(2026, 11, 23, 15, 0, tzinfo=UTC),
        )
    ],
)


def test_plain_text_rendering_is_clean() -> None:
    text = render_text(_VIEW)
    assert text == (
        "Cefalea tensional\n\n"
        "SUBJETIVO\nDolor de cabeza de 3 días.\nAlergia a penicilina.\n\n"
        "ANÁLISIS\nCefalea tensional.\n\n"
        "Firmado por dr-rut-12345678-9 el 2026-11-23 14:05 UTC.\n\n"
        "ADENDA 1 (2026-11-23 15:00 UTC, dr-rut-12345678-9)\n"
        "Se corrige: alergia a amoxicilina, no a penicilina.\n"
    )
    assert "\r" not in text and not re.search(r"[ \t]+\n", text)
    assert not re.search(r"[#*{}\[\]`]", text)
    assert "OBJETIVO" not in text  # empty sections are left out
    assert "01JABCDEFGHJKMNPQRSTVWXYZ0" not in text and "review" not in text


def test_markdown_rendering() -> None:
    markdown = render_markdown(_VIEW)
    assert markdown.startswith("# Cefalea tensional\n\n## Subjetivo\n\nDolor de cabeza")
    assert "## Análisis\n\nCefalea tensional." in markdown
    assert "## Objetivo" not in markdown
    assert "*Firmado por dr-rut-12345678-9 el 2026-11-23 14:05 UTC.*" in markdown
    assert "## Adenda 1" in markdown


@pytest.mark.parametrize("signed", [False, True])
def test_unsigned_note_has_no_signature_line(signed: bool) -> None:
    view = NoteView(
        title="T",
        sections=[_section("plan", "Plan", "Control.")],
        signed_by="dr" if signed else None,
        signed_at=datetime(2026, 1, 1, tzinfo=UTC) if signed else None,
    )
    assert ("Firmado por" in render_text(view)) is signed
