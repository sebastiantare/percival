"""Numbers in Spanish transcript text, written as digits or spoken as words --
used by the grounding validator (extraction/grounding.py) so that a vital
sign the model wrote as 117/82 is recognised in a segment that says "ciento
diecisiete ochenta y dos", and by the note number check (notes/assembly.py).
Moved from extraction/spanish_numbers.py unchanged (WP4a).

Pure functions over text already folded by percival.text.folding.fold()
(lowercase, no accents). Covers what consultations actually say: 0-999,999
in words, decimals with "coma"/"punto" ("treinta y seis coma ocho"), "y
medio", and digits with either decimal separator ("36,8", "36.8") or
Spanish thousands dots ("1.000"). A sequence of number words is split into
separate numbers where Spanish grammar would not continue one ("ciento
diecisiete ochenta y dos" -> 117, 82). Not a general-purpose parser:
ordinals, fractions other than "medio", and numbers above a million are out
of scope.
"""

import re

_UNITS = {
    "cero": 0,
    "un": 1,
    "uno": 1,
    "una": 1,
    "dos": 2,
    "tres": 3,
    "cuatro": 4,
    "cinco": 5,
    "seis": 6,
    "siete": 7,
    "ocho": 8,
    "nueve": 9,
}
_TEENS_AND_TWENTIES = {
    "diez": 10,
    "once": 11,
    "doce": 12,
    "trece": 13,
    "catorce": 14,
    "quince": 15,
    "dieciseis": 16,
    "diecisiete": 17,
    "dieciocho": 18,
    "diecinueve": 19,
    "veinte": 20,
    "veintiun": 21,
    "veintiuno": 21,
    "veintiuna": 21,
    "veintidos": 22,
    "veintitres": 23,
    "veinticuatro": 24,
    "veinticinco": 25,
    "veintiseis": 26,
    "veintisiete": 27,
    "veintiocho": 28,
    "veintinueve": 29,
}
_TENS = {
    "treinta": 30,
    "cuarenta": 40,
    "cincuenta": 50,
    "sesenta": 60,
    "setenta": 70,
    "ochenta": 80,
    "noventa": 90,
}
_HUNDREDS = {
    "cien": 100,
    "ciento": 100,
    "doscientos": 200,
    "doscientas": 200,
    "trescientos": 300,
    "trescientas": 300,
    "cuatrocientos": 400,
    "cuatrocientas": 400,
    "quinientos": 500,
    "quinientas": 500,
    "seiscientos": 600,
    "seiscientas": 600,
    "setecientos": 700,
    "setecientas": 700,
    "ochocientos": 800,
    "ochocientas": 800,
    "novecientos": 900,
    "novecientas": 900,
}
_DECIMAL_WORDS = frozenset({"coma", "punto"})

_DIGITS = re.compile(r"\d+(?:[.,]\d+)*")
_THOUSANDS_DOTS = re.compile(r"\d{1,3}(?:\.\d{3})+")
_WORD = re.compile(r"[a-z0-9]+")


def digit_numbers(text: str) -> list[float]:
    """Numbers written with digits. "117/82" -> [117, 82]; "36,8" and "36.8"
    -> [36.8]; "1.000" -> [1000]."""
    found: list[float] = []
    for match in _DIGITS.findall(text):
        if _THOUSANDS_DOTS.fullmatch(match):
            found.append(float(match.replace(".", "")))
            continue
        parts = re.split(r"[.,]", match)
        if len(parts) == 2:
            found.append(float(f"{parts[0]}.{parts[1]}"))
        else:
            # "1.2.3" or plain digits: take every run on its own.
            found.extend(float(p) for p in parts if p)
    return found


class _Group:
    """One number being read word by word."""

    def __init__(self) -> None:
        self.thousands = 0
        self.current = 0
        # What the last word was: None (nothing yet), "thousand", "hundreds",
        # "tens", "tens_y" (tens followed by "y") or "units".
        self.last: str | None = None

    @property
    def started(self) -> bool:
        return self.last is not None

    def value(self) -> int:
        return self.thousands + self.current

    def accepts(self, word: str) -> bool:
        if word in _HUNDREDS:
            return self.last in (None, "thousand")
        if word in _TENS or word in _TEENS_AND_TWENTIES:
            return self.last in (None, "thousand", "hundreds")
        if word in _UNITS:
            return self.last in (None, "thousand", "hundreds", "tens_y")
        if word == "mil":
            return self.last != "thousand" and self.thousands == 0
        return False

    def add(self, word: str) -> None:
        if word in _HUNDREDS:
            self.current += _HUNDREDS[word]
            self.last = "hundreds"
        elif word in _TENS:
            self.current += _TENS[word]
            self.last = "tens"
        elif word in _TEENS_AND_TWENTIES:
            self.current += _TEENS_AND_TWENTIES[word]
            self.last = "units"
        elif word in _UNITS:
            self.current += _UNITS[word]
            self.last = "units"
        elif word == "mil":
            self.thousands = (self.current or 1) * 1000
            self.current = 0
            self.last = "thousand"


def _read_integer(words: list[str], start: int) -> tuple[int | None, int]:
    """Reads one integer in words starting at `start`; returns (value or
    None, index of the first word not consumed)."""
    group = _Group()
    i = start
    while i < len(words):
        word = words[i]
        if word == "y" and group.last == "tens" and i + 1 < len(words) and words[i + 1] in _UNITS:
            group.last = "tens_y"
            i += 1
            continue
        if not group.accepts(word):
            break
        group.add(word)
        i += 1
    if not group.started:
        return None, start
    if i == start + 1 and words[start] == "ciento":
        # "ciento" never stands alone ("cien" does): "por ciento" is a percent.
        return None, start
    return group.value(), i


def word_numbers(text: str) -> list[float]:
    """Numbers spoken as words: "ciento diecisiete ochenta y dos" ->
    [117, 82]; "treinta y seis coma ocho" -> [36.8]; "treinta y ocho y
    medio" -> [38.5]."""
    words = _WORD.findall(text)
    found: list[float] = []
    i = 0
    while i < len(words):
        value, nxt = _read_integer(words, i)
        if value is None:
            i += 1
            continue
        number = float(value)
        if nxt + 1 < len(words) and words[nxt] in _DECIMAL_WORDS:
            if words[nxt + 1].isdigit():
                number = float(f"{value}.{words[nxt + 1]}")
                nxt += 2
            else:
                fraction, after = _read_integer(words, nxt + 1)
                if fraction is not None:
                    number = float(f"{value}.{fraction}")
                    nxt = after
        elif nxt + 1 < len(words) and words[nxt] == "y" and words[nxt + 1] in ("medio", "media"):
            number += 0.5
            nxt += 2
        found.append(number)
        i = nxt
    return found


def numbers_in_text(text: str) -> list[float]:
    """Every number in `text` (already folded), digits and words."""
    return digit_numbers(text) + word_numbers(text)
