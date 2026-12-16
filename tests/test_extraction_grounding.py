"""Grounding validator (percival.extraction.grounding) and the shared text
helpers it builds on (percival.text: folding, Spanish number reading) --
pure functions, no LLM, no database. specs/clinical-extraction: Grounding
(no invention), Provenance on every extracted fact."""

import ast
from pathlib import Path

import pytest

from percival.extraction.grounding import (
    DROP_NO_LEXICAL_SUPPORT,
    DROP_NO_VALID_CITATION,
    CitedSegment,
    Support,
    content_tokens,
    ground_numbers,
    ground_statement,
    ground_text,
    numeric_support,
    resolve_citations,
    text_support,
    tokens_match,
)
from percival.text.folding import fold
from percival.text.spanish_numbers import digit_numbers, numbers_in_text, word_numbers

_SRC = Path(__file__).resolve().parents[1] / "src" / "percival"


def _imported_modules(package: str) -> set[str]:
    found: set[str] = set()
    for path in (_SRC / package).glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module:
                found.add(node.module)
            elif isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
    return found


def test_notes_do_not_reach_into_extraction_internals() -> None:
    """The note stage uses the extraction's data model (schema, service),
    never the grounding validator's internals: shared text helpers live in
    percival.text."""
    imported = _imported_modules("notes")
    assert "percival.extraction.grounding" not in imported
    assert "percival.extraction.spanish_numbers" not in imported
    assert {"percival.text.folding", "percival.text.spanish_numbers"} <= imported


def _segments(*texts: str, low: frozenset[int] = frozenset()) -> dict[int, CitedSegment]:
    return {
        i: CitedSegment(id=f"SEG{i:023d}", index=i, text=t, low_confidence=i in low)
        for i, t in enumerate(texts)
    }


# --- normalization ---------------------------------------------------------


def test_fold_removes_accents_and_case() -> None:
    assert fold("Penicilína ÁRBOL Ñandú") == "penicilina arbol nandu"


def test_content_tokens_drop_stopwords_numbers_and_unify_units() -> None:
    assert content_tokens("Tomo 50 mg de Losec cada noche") == [
        "tomo",
        "miligramo",
        "losec",
        "noche",
    ]
    assert content_tokens("cincuenta miligramos") == ["miligramo"]


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("penicilina", "penicilina", True),
        ("abdominal", "abdomen", True),  # shared 5-letter stem
        ("alergica", "alergia", True),
        ("dolor", "duele", False),
        ("tos", "tose", False),  # short words must be equal
    ],
)
def test_tokens_match(a: str, b: str, expected: bool) -> None:
    assert tokens_match(a, b) is expected


# --- Spanish numbers ---------------------------------------------------------


def test_digit_numbers() -> None:
    assert digit_numbers("presion 117/82, pulso 63") == [117, 82, 63]
    assert digit_numbers("temperatura 36,8 o 36.8") == [36.8, 36.8]
    assert digit_numbers("1.000 mg") == [1000]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ciento diecisiete ochenta y dos", [117, 82]),
        ("sesenta y tres latidos por minuto", [63]),
        ("treinta y seis coma ocho grados", [36.8]),
        ("treinta y ocho y medio", [38.5]),
        ("mil doscientos cincuenta", [1250]),
        ("cien", [100]),
        ("noventa y ocho por ciento", [98]),
        ("doscientos cincuenta mililitros", [250]),
    ],
)
def test_word_numbers(text: str, expected: list[float]) -> None:
    assert word_numbers(fold(text)) == expected


def test_numbers_in_text_combines_digits_and_words() -> None:
    assert sorted(numbers_in_text(fold("tu presión es 117 sobre ochenta y dos"))) == [82, 117]


# --- support checks ----------------------------------------------------------


def test_text_support_is_accent_and_case_insensitive() -> None:
    assert text_support("Alergia a la PENICILINA", ["soy alérgica a la penicilína"]) == (
        Support.STRONG
    )


def test_text_support_partial_is_weak() -> None:
    value = "dolor abdominal en fosa iliaca derecha"
    assert text_support(value, ["me duele la guata, abajo a la derecha"]) is Support.WEAK


def test_text_support_none_when_nothing_matches() -> None:
    assert text_support("hipertensión arterial", ["hace frío hoy, ¿no?"]) is Support.NONE


def test_text_support_numbers_inside_text() -> None:
    assert text_support("50 mg", ["tomo cincuenta miligramos"]) is Support.STRONG
    # Same number, different unit: kept, but only weakly supported.
    assert text_support("50 mg", ["tomo 50 microgramos"]) is Support.WEAK
    # Words match but the number is not found: weak, never dropped.
    assert text_support("losartán 100 mg", ["tomo losartán 50 mg"]) is Support.WEAK


def test_numeric_support_never_none() -> None:
    assert numeric_support([117, 82], ["tu presión es 117/82"]) is Support.STRONG
    assert numeric_support([117, 82], ["ciento diecisiete ochenta y dos"]) is Support.STRONG
    assert numeric_support([117, 82], ["la presión está bien"]) is Support.WEAK


def test_statement_support_cue_word() -> None:
    segs = _segments("no tengo ninguna alergia", "todo bien")
    assert ground_statement([0], segs, cue_words=["alergia"]).support is Support.STRONG
    assert ground_statement([1], segs, cue_words=["alergia"]).support is Support.WEAK


# --- citations ---------------------------------------------------------------


def test_resolve_citations_keeps_order_drops_duplicates_reports_invalid() -> None:
    segs = _segments("a", "b", "c")
    valid, invalid = resolve_citations([2, 0, 2, 7, -1], segs)
    assert [s.index for s in valid] == [2, 0]
    assert invalid == [7, -1]


def test_fact_without_a_valid_citation_is_dropped() -> None:
    segs = _segments("soy alérgica a la penicilina")
    verdict = ground_text("penicilina", [42], segs)
    assert verdict.dropped
    assert verdict.drop_reason == DROP_NO_VALID_CITATION
    assert verdict.spans == []
    assert verdict.invalid_citations == [42]


def test_fact_citing_an_unrelated_segment_is_dropped() -> None:
    segs = _segments("¿cómo estuvo el cumpleaños de su nieta?", "soy alérgica a la penicilina")
    verdict = ground_text("penicilina", [0], segs)
    assert verdict.drop_reason == DROP_NO_LEXICAL_SUPPORT


def test_valid_and_invalid_citations_mixed_keeps_the_valid_span() -> None:
    segs = _segments("soy alérgica a la penicilina")
    verdict = ground_text("penicilina", [0, 9], segs)
    assert not verdict.dropped
    assert verdict.spans == [segs[0].id]
    assert verdict.invalid_citations == [9]


def test_low_confidence_segment_is_reported() -> None:
    segs = _segments("tomo losartán", "en la mañana", low=frozenset({1}))
    assert ground_text("losartán", [0], segs).low_asr_confidence is False
    assert ground_text("losartán en la mañana", [0, 1], segs).low_asr_confidence is True


def test_spoken_vitals_are_strongly_grounded() -> None:
    segs = _segments("su presión es ciento diecisiete ochenta y dos")
    verdict = ground_numbers([117, 82], [0], segs)
    assert verdict.support is Support.STRONG
    assert verdict.spans == [segs[0].id]


def test_numbers_not_found_are_weak_not_dropped() -> None:
    segs = _segments("su presión está normal")
    verdict = ground_numbers([120, 80], [0], segs)
    assert not verdict.dropped
    assert verdict.support is Support.WEAK
