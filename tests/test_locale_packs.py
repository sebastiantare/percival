"""Locale pack loading -- specs/transcription: Spanish medical vocabulary
accuracy, Locale pack selection."""

from percival.locale.packs import (
    DEFAULT_BOOST_KEYWORDS_MAX,
    DEFAULT_BOOST_PROMPT_MAX_CHARS,
    DrugBrand,
    LocalePack,
    build_boost_instruction,
    build_boost_keywords,
    build_boost_prompt,
    load_locale_pack,
)


def test_exact_locale_match_has_no_fallback() -> None:
    loaded = load_locale_pack("es-CL")

    assert loaded.used_fallback is False
    assert loaded.pack.locale == "es-CL"
    assert len(loaded.pack.drug_brands) > 0


def test_unknown_locale_falls_back_to_base_pack() -> None:
    loaded = load_locale_pack("es-CO")

    assert loaded.used_fallback is True
    assert loaded.requested_locale == "es-CO"
    assert loaded.pack.locale == "es-base"


def test_build_boost_prompt_includes_drug_brands() -> None:
    loaded = load_locale_pack("es-CL")

    prompt = build_boost_prompt(loaded.pack)

    assert "Tapsin" in prompt
    assert prompt.startswith(loaded.pack.drug_brands[0].brand)


def test_build_boost_prompt_respects_char_budget() -> None:
    pack = LocalePack(
        locale="es-XX",
        source="test",
        medical_terms=["a" * 100 for _ in range(20)],
        drug_brands=[],
    )

    prompt = build_boost_prompt(pack, max_chars=250)

    assert len(prompt) <= 250


def test_build_boost_prompt_default_budget_is_reasonable() -> None:
    assert 0 < DEFAULT_BOOST_PROMPT_MAX_CHARS <= 1000


def test_build_boost_instruction_is_a_sentence_not_a_keyword_dump() -> None:
    loaded = load_locale_pack("es-CL")

    instruction = build_boost_instruction(loaded.pack)

    # gpt-4o-transcribe's prompt field wants free text guidance, not the
    # bare comma list whisper-1 wants (build_boost_prompt) -- the bug this
    # guards against: feeding the realtime model the raw keyword dump made
    # it echo chunks of that list back as if they were spoken.
    assert instruction.startswith("This is a clinical consultation")
    assert "Tapsin" in instruction  # still includes example brands...
    assert instruction.count(",") < len(loaded.pack.drug_brands)  # ...but not all of them


def test_build_boost_instruction_caps_example_count() -> None:
    loaded = load_locale_pack("es-CL")

    instruction = build_boost_instruction(loaded.pack, max_examples=3)

    included = sum(1 for b in loaded.pack.drug_brands if b.brand in instruction)
    assert included <= 3


def test_build_boost_instruction_handles_pack_with_no_drug_brands() -> None:
    pack = LocalePack(locale="es-base", source="test", medical_terms=["fiebre"], drug_brands=[])

    instruction = build_boost_instruction(pack)

    assert "es-base" in instruction
    assert "pharmacy brand names" not in instruction


def test_build_boost_instruction_without_brands_lists_no_terms() -> None:
    loaded = load_locale_pack("es-CL")

    instruction = build_boost_instruction(loaded.pack, include_brand_examples=False)

    assert instruction.startswith("This is a clinical consultation in es-CL")
    assert not any(b.brand in instruction for b in loaded.pack.drug_brands)
    assert "pharmacy brand names" not in instruction


def _pack(brands: list[str], terms: list[str]) -> LocalePack:
    return LocalePack(
        locale="es-XX",
        source="test",
        medical_terms=terms,
        drug_brands=[DrugBrand(brand=b, generic="g") for b in brands],
    )


def test_build_boost_keywords_puts_brands_before_terms() -> None:
    keywords = build_boost_keywords(_pack(["Tapsin", "Kitadol"], ["colecistitis", "disnea"]))

    assert keywords == ["Tapsin", "Kitadol", "colecistitis", "disnea"]


def test_build_boost_keywords_from_real_pack_starts_with_its_brands() -> None:
    loaded = load_locale_pack("es-CL")

    keywords = build_boost_keywords(loaded.pack)

    assert keywords[0] == loaded.pack.drug_brands[0].brand
    assert "Tapsin" in keywords
    assert len(keywords) <= DEFAULT_BOOST_KEYWORDS_MAX == 60


def test_build_boost_keywords_respects_the_cap() -> None:
    pack = _pack([f"Marca{i}" for i in range(10)], [f"termino{i}" for i in range(10)])

    keywords = build_boost_keywords(pack, max_keywords=12)

    assert len(keywords) == 12
    assert keywords[:10] == [f"Marca{i}" for i in range(10)]


def test_build_boost_keywords_drops_forbidden_characters() -> None:
    pack = _pack(["<Tapsin>", "Kita\ndol", "Ok"], ["dolor\r", "a > b", "fiebre"])

    assert build_boost_keywords(pack) == ["Ok", "fiebre"]


def test_build_boost_keywords_dedupes_case_insensitively_and_strips() -> None:
    pack = _pack(["Tapsin", "  tapsin "], ["TAPSIN", "fiebre", "Fiebre", "  ", ""])

    assert build_boost_keywords(pack) == ["Tapsin", "fiebre"]


def test_build_boost_keywords_of_empty_pack() -> None:
    assert build_boost_keywords(_pack([], [])) == []
