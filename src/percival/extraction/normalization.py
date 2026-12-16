"""Medication-name normalization against the session's locale pack --
specs/clinical-extraction: Clinical coding ("medication names with a
normalized identifier where a match exists in the locale pack").

The locale packs carry brand -> generic pairs (locale/data/*.json) and no
other identifier, so the normalized identifier is the generic name. The
match is accent- and case-insensitive on whole words: a brand matches when
its words appear consecutively in the stated name ("Losec 20" -> omeprazol);
failing that, a generic matches when all of its words appear in the name
("metformina 850" -> metformina). The longest match wins. The annotation is
advisory and never replaces the stated name.
"""

from percival.extraction.schema import MedicationNormalization
from percival.locale.packs import LocalePack
from percival.text.folding import words


def _contains_run(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    return any(
        haystack[i : i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1)
    )


def normalize_medication(name: str, pack: LocalePack) -> MedicationNormalization | None:
    name_words = words(name)
    if not name_words:
        return None
    source = f"locale_pack:{pack.locale}"

    brand_matches = [
        brand for brand in pack.drug_brands if _contains_run(name_words, words(brand.brand))
    ]
    if brand_matches:
        best = max(brand_matches, key=lambda b: len(words(b.brand)))
        return MedicationNormalization(
            generic_name=best.generic, matched_term=best.brand, match_type="brand", source=source
        )

    generics = sorted({brand.generic for brand in pack.drug_brands})
    generic_matches = [
        generic
        for generic in generics
        if (generic_words := words(generic)) and set(generic_words) <= set(name_words)
    ]
    if generic_matches:
        best_generic = max(generic_matches, key=lambda g: len(words(g)))
        return MedicationNormalization(
            generic_name=best_generic,
            matched_term=best_generic,
            match_type="generic",
            source=source,
        )
    return None
