"""Grounding validator -- specs/clinical-extraction: Grounding (no
invention), Provenance on every extracted fact; design.md D3 ("a
post-validation step drops any field whose spans don't exist or whose value
has no lexical support in the cited segments").

Pure Python, no LLM, no database: given a value the model extracted, the
reference numbers it cited and the transcript's segments, decide

1. which citations are real -- every reference must resolve to a segment of
   this transcript; a fact with no valid citation is dropped
   ("no_valid_citation");
2. how well the cited segments support the value:
   - text: accent- and case-insensitive token overlap over content words
     (stopwords removed; a crude stem match lets "abdominal" meet
     "abdomen", "alérgica" meet "alergia"). No overlap at all -> dropped
     ("no_lexical_support"); partial overlap -> kept as WEAK;
   - numbers (vital signs, and the digits inside doses): a number must
     appear in the cited segments as digits or as Spanish number words
     ("ciento diecisiete" = 117, see percival/text/spanish_numbers.py). A number that
     cannot be found is never a reason to drop -- speech recognition may
     have rendered it in a form this module does not read -- it makes the
     support WEAK;
   - statements without a value (e.g. "no known allergies"): citations
     only, plus an optional cue word; no cue -> WEAK;
3. whether any cited segment is flagged low_confidence by the ASR stage.

The caller (assembly.py) turns WEAK into the weak_grounding + needs_review
flags and records every drop. Each check is a small function so it can grow
(synonyms, semantic support, normalization annotations) without touching the
stage.

Accent/case folding and Spanish number reading live in percival.text, shared
with notes/assembly.py.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from percival.text.folding import fold, words
from percival.text.spanish_numbers import numbers_in_text

# A value whose content words are less than half found in the cited
# segments is only weakly supported.
STRONG_SUPPORT_RATIO = 0.5
# Two words "match" when equal, or when both are at least this long and
# share a prefix of this length (a crude Spanish stem).
STEM_PREFIX = 5
_NUMBER_TOLERANCE = 1e-6

DROP_NO_VALID_CITATION = "no_valid_citation"
DROP_NO_LEXICAL_SUPPORT = "no_lexical_support"

# Folded Spanish function words and fillers: never evidence on their own.
_STOPWORD_TEXT = """
    a al algo algun alguna algunas alguno algunos ante asi aun bajo bien cada como con contra
    cual cuando de del desde donde dos e el ella ellas ello ellos en entre era es esa ese eso
    esta estaba estan estar este esto estos estas fue fueron ha hace hacia han hasta hay he la
    las le les lo los mas me mi mis muy nada ni no nos o os otra otro para pero poco por porque
    que se sea segun ser si sin sobre solo son su sus tal tambien te tengo tiene tienen todo tu
    tus un una unas uno unos usted ya yo eh ah mmm pues bueno entonces osea
"""
_STOPWORDS = frozenset(_STOPWORD_TEXT.split())

# Unit spellings folded to one form, so "50 mg" meets "cincuenta miligramos"
# (and does not meet "50 microgramos").
_UNIT_FORMS = {
    "mg": "miligramo",
    "miligramo": "miligramo",
    "miligramos": "miligramo",
    "mcg": "microgramo",
    "ug": "microgramo",
    "microgramo": "microgramo",
    "microgramos": "microgramo",
    "g": "gramo",
    "gr": "gramo",
    "gramo": "gramo",
    "gramos": "gramo",
    "ml": "mililitro",
    "cc": "mililitro",
    "mililitro": "mililitro",
    "mililitros": "mililitro",
    "ui": "unidad",
    "u": "unidad",
    "unidad": "unidad",
    "unidades": "unidad",
    "kg": "kilo",
    "kilo": "kilo",
    "kilos": "kilo",
    "kilogramo": "kilo",
    "kilogramos": "kilo",
}


class Support(StrEnum):
    STRONG = "strong"
    WEAK = "weak"
    NONE = "none"


@dataclass(frozen=True)
class CitedSegment:
    """What the validator needs to know about one transcript segment."""

    id: str
    index: int
    text: str
    low_confidence: bool = False


@dataclass(frozen=True)
class Grounding:
    """The verdict for one fact. `drop_reason` set means the fact must not be
    emitted; otherwise `spans` (segment ULIDs, citation order, no
    duplicates) is non-empty."""

    spans: list[str]
    support: Support
    drop_reason: str | None
    low_asr_confidence: bool
    invalid_citations: list[int]

    @property
    def dropped(self) -> bool:
        return self.drop_reason is not None


def _is_number_word(word: str) -> bool:
    return word.isdigit() or bool(numbers_in_text(word))


def content_tokens(text: str) -> list[str]:
    """Folded words that carry meaning: stopwords, numbers (digits or
    words) and one-letter words removed; unit spellings unified."""
    tokens = []
    for word in words(text):
        unit = _UNIT_FORMS.get(word)
        if unit is not None:
            tokens.append(unit)
            continue
        if len(word) < 2 or word in _STOPWORDS or _is_number_word(word):
            continue
        tokens.append(word)
    return tokens


def tokens_match(a: str, b: str) -> bool:
    if a == b:
        return True
    if len(a) < STEM_PREFIX or len(b) < STEM_PREFIX:
        return False
    return a[:STEM_PREFIX] == b[:STEM_PREFIX]


def _numbers_found(numbers: Iterable[float], available: Sequence[float]) -> bool:
    return all(any(abs(n - a) < _NUMBER_TOLERANCE for a in available) for n in numbers)


def numeric_support(numbers: Sequence[float], cited_texts: Sequence[str]) -> Support:
    """STRONG when every number appears in the cited text, else WEAK --
    never NONE (see the module docstring)."""
    available = [n for text in cited_texts for n in numbers_in_text(fold(text))]
    return Support.STRONG if _numbers_found(numbers, available) else Support.WEAK


def text_support(value: str, cited_texts: Sequence[str]) -> Support:
    value_tokens = content_tokens(value)
    value_numbers = numbers_in_text(fold(value))
    cited_tokens = {token for text in cited_texts for token in content_tokens(text)}
    available_numbers = [n for text in cited_texts for n in numbers_in_text(fold(text))]
    numbers_ok = _numbers_found(value_numbers, available_numbers)

    if not value_tokens:
        if value_numbers:
            return Support.STRONG if numbers_ok else Support.WEAK
        # Nothing checkable (a value made only of stopwords).
        return Support.WEAK

    matched = sum(1 for t in value_tokens if any(tokens_match(t, c) for c in cited_tokens))
    if matched == 0:
        # Matching numbers alone keep a value (e.g. a dose whose unit was
        # said differently), but only as weak support.
        return Support.WEAK if value_numbers and numbers_ok else Support.NONE
    if matched / len(value_tokens) < STRONG_SUPPORT_RATIO or not numbers_ok:
        return Support.WEAK
    return Support.STRONG


def statement_support(cited_texts: Sequence[str], cue_words: Sequence[str]) -> Support:
    """For facts with no value to compare (e.g. "no known allergies"):
    STRONG when a cue word appears in the cited text (or no cue is given),
    else WEAK."""
    if not cue_words:
        return Support.STRONG
    cited_tokens = {token for text in cited_texts for token in content_tokens(text)}
    cues = [token for cue in cue_words for token in content_tokens(cue)]
    if any(tokens_match(cue, c) for cue in cues for c in cited_tokens):
        return Support.STRONG
    return Support.WEAK


def resolve_citations(
    cites: Sequence[int], segments: Mapping[int, CitedSegment]
) -> tuple[list[CitedSegment], list[int]]:
    """(the cited segments that exist, in citation order without duplicates;
    the references that resolve to nothing)."""
    valid: list[CitedSegment] = []
    invalid: list[int] = []
    seen: set[int] = set()
    for ref in cites:
        if ref in seen:
            continue
        seen.add(ref)
        segment = segments.get(ref)
        if segment is None:
            invalid.append(ref)
        else:
            valid.append(segment)
    return valid, invalid


def _verdict(cited: list[CitedSegment], invalid: list[int], support: Support) -> Grounding:
    if not cited:
        return Grounding([], Support.NONE, DROP_NO_VALID_CITATION, False, invalid)
    drop = DROP_NO_LEXICAL_SUPPORT if support is Support.NONE else None
    return Grounding(
        spans=[s.id for s in cited],
        support=support,
        drop_reason=drop,
        low_asr_confidence=any(s.low_confidence for s in cited),
        invalid_citations=invalid,
    )


def ground_text(
    value: str, cites: Sequence[int], segments: Mapping[int, CitedSegment]
) -> Grounding:
    cited, invalid = resolve_citations(cites, segments)
    support = text_support(value, [s.text for s in cited]) if cited else Support.NONE
    return _verdict(cited, invalid, support)


def ground_numbers(
    numbers: Sequence[float], cites: Sequence[int], segments: Mapping[int, CitedSegment]
) -> Grounding:
    cited, invalid = resolve_citations(cites, segments)
    support = numeric_support(numbers, [s.text for s in cited]) if cited else Support.NONE
    return _verdict(cited, invalid, support)


def ground_statement(
    cites: Sequence[int],
    segments: Mapping[int, CitedSegment],
    *,
    cue_words: Sequence[str] = (),
) -> Grounding:
    cited, invalid = resolve_citations(cites, segments)
    support = statement_support([s.text for s in cited], cue_words) if cited else Support.NONE
    return _verdict(cited, invalid, support)
