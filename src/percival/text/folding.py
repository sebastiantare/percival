"""Accent- and case-insensitive text comparison: fold() and words().
Moved from extraction/grounding.py unchanged (WP4a) so notes/assembly.py
can use it without reaching into the extraction package."""

import re
import unicodedata

_WORD = re.compile(r"[a-z0-9]+")


def fold(text: str) -> str:
    """Lowercase, accents removed ("Ñandú" -> "nandu"); "µg" kept as a unit."""
    text = text.replace("µg", "mcg").replace("μg", "mcg")
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold()


def words(text: str) -> list[str]:
    """Folded alphanumeric words."""
    return _WORD.findall(fold(text))
