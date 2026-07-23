"""Locale pack loading -- specs/transcription: Spanish medical vocabulary
accuracy, Locale pack selection."""

from percival.locale.packs import (
    DEFAULT_BOOST_PROMPT_MAX_CHARS,
    LocalePack,
    build_boost_instruction,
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
