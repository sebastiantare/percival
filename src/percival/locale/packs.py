"""Locale pack loading -- specs/transcription: Spanish medical vocabulary
accuracy, Locale pack selection.

Packs are DATA, not code (explicit spec requirement): each pack is a JSON
file under locale/data/. Editing, adding, or removing terms in that file
takes effect on the next transcription -- no code change, no deployment.
Nothing here caches a pack across calls, precisely so an ops edit to a
running instance's data file is picked up immediately.
"""

import json
from importlib import resources

from pydantic import BaseModel

BASE_LOCALE = "es-base"
_DATA_ANCHOR = "percival.locale"

# OpenAI's transcription `prompt` field is capped around 224 tokens; this
# is a conservative character budget under that (not a token count -- exact
# tokenization varies, so this stays comfortably below the limit rather
# than trying to match it precisely).
DEFAULT_BOOST_PROMPT_MAX_CHARS = 900


class DrugBrand(BaseModel):
    brand: str
    generic: str


class LocalePack(BaseModel):
    locale: str
    source: str
    medical_terms: list[str]
    drug_brands: list[DrugBrand]


class LoadedLocalePack(BaseModel):
    pack: LocalePack
    requested_locale: str
    used_fallback: bool


def _read_pack_file(locale: str) -> LocalePack | None:
    path = resources.files(_DATA_ANCHOR).joinpath("data", f"{locale}.json")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return LocalePack.model_validate(json.loads(raw))


def load_locale_pack(locale: str) -> LoadedLocalePack:
    """specs/transcription: Locale pack selection -- exact match first,
    else the base Spanish pack, with the fallback reported so callers can
    flag it (Transcript.locale_pack_fallback)."""
    pack = _read_pack_file(locale)
    if pack is not None:
        return LoadedLocalePack(pack=pack, requested_locale=locale, used_fallback=False)

    base = _read_pack_file(BASE_LOCALE)
    if base is None:
        raise FileNotFoundError(f"Base locale pack {BASE_LOCALE!r} is missing.")
    return LoadedLocalePack(pack=base, requested_locale=locale, used_fallback=True)


def build_boost_prompt(
    pack: LocalePack, *, max_chars: int = DEFAULT_BOOST_PROMPT_MAX_CHARS
) -> str:
    """For whisper-1 (batch path, openai_provider.py): per the OpenAI SDK's
    own field docs, "For whisper-1, the prompt is a list of keywords" -- a
    bare comma-separated glossary is the officially correct shape for this
    model specifically.

    Drug brand names first (highest clinical/ASR-error stakes -- a
    misheard dosage or drug name is a patient-safety issue in a way a
    misheard general term usually isn't), then general terms, packed into a
    single comma-separated glossary hint until the budget runs out."""
    terms = [b.brand for b in pack.drug_brands] + pack.medical_terms
    out: list[str] = []
    length = 0
    for term in terms:
        addition = len(term) + 2  # ", " separator
        if length + addition > max_chars:
            break
        out.append(term)
        length += addition
    return ", ".join(out)


DEFAULT_BOOST_INSTRUCTION_MAX_EXAMPLES = 10


def build_boost_instruction(
    pack: LocalePack, *, max_examples: int = DEFAULT_BOOST_INSTRUCTION_MAX_EXAMPLES
) -> str:
    """For gpt-4o-transcribe / gpt-4o-mini-transcribe (realtime path,
    openai_realtime.py): the SAME field docs say "For gpt-4o-transcribe
    models... the prompt is a free text string, for example 'expect words
    related to technology'" -- a different shape entirely from whisper-1's.

    Feeding these models the raw keyword dump built by build_boost_prompt()
    was a real bug, confirmed live: with a quiet/uncertain audio segment,
    the model would echo chunks of that keyword list back verbatim as if
    they'd been spoken, repeatedly, throughout a session. A short natural-
    language sentence naming a handful of examples (not the whole list)
    matches the documented prompt style for this model family and gives
    the model far less raw text to regurgitate if it does fall back on the
    prompt during a low-signal segment."""
    brand_examples = ", ".join(b.brand for b in pack.drug_brands[:max_examples])
    sentence = (
        f"This is a clinical consultation in {pack.locale}. Expect Spanish medical "
        f"terminology and dosages."
    )
    if brand_examples:
        sentence += f" Local pharmacy brand names may include: {brand_examples}."
    return sentence
