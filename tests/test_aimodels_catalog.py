"""Model catalog (percival.aimodels) -- plan 2026-11-22 section 3: loading,
both overrides, validation errors, retirement warnings, role resolution and
the ASR provider registry. No network."""

import logging
import tomllib
from datetime import date
from importlib import resources
from pathlib import Path

import pytest

from percival.aimodels import ModelCatalogError, load_catalog, resolve_asr, resolve_llm
from percival.aimodels import catalog as catalog_module
from percival.aimodels.catalog import parse_catalog, retirement_warnings
from percival.aimodels.schema import ASR_PROVIDER_MODES, ROLE_REQUIREMENTS, ModelCatalog
from percival.asr import registry
from percival.config import Settings

TODAY = date(2026, 11, 22)


def _settings(**overrides: object) -> Settings:
    return Settings(**overrides)


def _default_toml() -> str:
    return resources.files("percival.aimodels").joinpath("default_models.toml").read_text("utf-8")


def _write_catalog(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "models.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _replace(text: str, old: str, new: str) -> str:
    assert old in text, f"test setup: {old!r} not found in the default catalog"
    return text.replace(old, new, 1)


def _set_role(text: str, role: str, profile_key: str | None) -> str:
    """Rewrites (or with None, deletes) the [roles] line for `role`."""
    lines = text.splitlines(keepends=True)
    prefix = f'"{role}"'
    matches = [i for i, line in enumerate(lines) if line.startswith(prefix)]
    assert len(matches) == 1, f"test setup: role line for {role!r} not found"
    if profile_key is None:
        del lines[matches[0]]
    else:
        lines[matches[0]] = f'{prefix} = "{profile_key}"\n'
    return "".join(lines)


# --- loading -----------------------------------------------------------------


def test_default_catalog_loads_with_every_role_on_its_planned_profile() -> None:
    catalog = load_catalog(_settings(), today=TODAY)

    assert catalog.roles == {
        "asr.batch": "openai/whisper-1",
        "asr.realtime": "openai/gpt-4o-mini-transcribe",
        "llm.classifier": "anthropic/claude-haiku-5-5",
        "llm.extractor": "anthropic/claude-sonnet-5-5",
        "llm.notes": "anthropic/claude-sonnet-5-5",
        "llm.templates": "anthropic/claude-sonnet-5-5",
        "llm.prediagnosis": "anthropic/claude-opus-5-5",
    }
    assert set(catalog.roles) == set(ROLE_REQUIREMENTS)


def test_default_asr_profiles_declare_the_planned_capabilities() -> None:
    catalog = load_catalog(_settings(), today=TODAY)

    whisper = catalog.asr["openai/whisper-1"]
    assert whisper.key == "openai/whisper-1"
    assert (whisper.model, whisper.modes) == ("whisper-1", ["batch"])
    assert (whisper.timestamps, whisper.confidence, whisper.prompt_style) == (
        "word",
        "segment_logprob",
        "glossary",
    )
    assert whisper.keywords is False
    assert whisper.language_param == "language"
    assert whisper.price_per_minute_usd == 0.006
    assert whisper.retires_on == date(2027, 2, 26)
    assert whisper.verified_live == date(2026, 7, 25)

    mini = catalog.asr["openai/gpt-4o-mini-transcribe"]
    assert mini.modes == ["realtime"]
    assert (mini.timestamps, mini.confidence, mini.prompt_style) == (
        "none",
        "token_logprobs",
        "instruction",
    )
    assert mini.turn_detection == "server_vad"
    assert (mini.vad_threshold, mini.vad_silence_ms) == (0.6, 700)
    assert mini.retires_on == date(2027, 2, 26)

    batch_successor = catalog.asr["openai/gpt-transcribe"]
    assert batch_successor.modes == ["batch", "realtime"]
    assert (batch_successor.timestamps, batch_successor.confidence) == ("none", "none")
    assert batch_successor.keywords is True
    assert batch_successor.language_param == "languages"
    assert batch_successor.turn_detection == "client_commit"
    assert batch_successor.price_per_minute_usd == 0.0045
    assert batch_successor.verified_live is None
    assert batch_successor.retires_on is None

    live = catalog.asr["openai/gpt-live-transcribe"]
    assert live.modes == ["realtime"]
    assert live.keywords is True
    assert live.turn_detection == "client_commit"
    assert live.price_per_minute_usd == 0.017
    assert live.verified_live is None


def test_default_llm_profiles_declare_the_planned_capabilities() -> None:
    catalog = load_catalog(_settings(), today=TODAY)

    expected = {
        "anthropic/claude-haiku-5-5": ("claude-haiku-5-5", 0.10, 0.50, "low"),
        "anthropic/claude-sonnet-5-5": ("claude-sonnet-5-5", 2.0, 10.0, "medium"),
        "anthropic/claude-opus-5-5": ("claude-opus-5-5", 4.0, 20.0, "high"),
    }
    # OpenAI text models shipped as an alternative: present, but no default
    # role points at them.
    openai_expected = {
        "openai/gpt-6.2-sol": ("gpt-6.2-sol", 2.0, 10.0, 0.10, "medium"),
        "openai/gpt-6-luna": ("gpt-6-luna", 0.10, 0.50, 0.01, "medium"),
    }
    # Plus the development-only scripted profile (provider "fake", priced at
    # zero), which production refuses to resolve.
    assert set(catalog.llm) == set(expected) | set(openai_expected) | {"fake/scripted"}
    assert not set(catalog.roles.values()) & set(openai_expected)
    for key, (model, price_in, price_out, cache_read, effort) in openai_expected.items():
        profile = catalog.llm[key]
        assert profile.provider == "openai"
        assert profile.model == model
        assert (profile.price_in_per_mtok_usd, profile.price_out_per_mtok_usd) == (
            price_in,
            price_out,
        )
        assert profile.cache_read_price_per_mtok_usd == cache_read
        assert profile.effort == effort
        assert profile.structured_output == "json_schema"
        # The OpenAI adapter never sends temperature for these, has no
        # thinking parameter, and the registry refuses a refusal fallback.
        assert profile.sampling_params is False
        assert profile.thinking == "none"
        assert profile.refusal_fallback == "off"
    fake = catalog.llm["fake/scripted"]
    assert fake.provider == "fake"
    assert (fake.price_in_per_mtok_usd, fake.price_out_per_mtok_usd) == (0.0, 0.0)
    for key, (model, price_in, price_out, effort) in expected.items():
        profile = catalog.llm[key]
        assert profile.provider == "anthropic"
        assert profile.model == model
        assert (profile.price_in_per_mtok_usd, profile.price_out_per_mtok_usd) == (
            price_in,
            price_out,
        )
        assert profile.effort == effort
        assert profile.structured_output == "json_schema"
        assert profile.sampling_params is False
        assert profile.temperature is None
        assert profile.thinking == "adaptive"
        assert profile.max_output_tokens == 16000

    # Haiku 5.5 has no server-side refusal fallback; the other two opt in.
    assert catalog.llm["anthropic/claude-haiku-5-5"].refusal_fallback == "off"
    assert catalog.llm["anthropic/claude-sonnet-5-5"].refusal_fallback == "default"
    assert catalog.llm["anthropic/claude-opus-5-5"].refusal_fallback == "default"
    sonnet = catalog.llm["anthropic/claude-sonnet-5-5"]
    assert sonnet.cache_read_price_per_mtok_usd == 0.10  # stated, not 0.1x
    assert sonnet.cache_write_price_per_mtok_usd == pytest.approx(2.50)


def _llm_profile_table(**fields: object) -> str:
    base: dict[str, object] = {
        "provider": "anthropic",
        "model": "x",
        "structured_output": "json_schema",
        "sampling_params": False,
        "thinking": "adaptive",
        "max_output_tokens": 10,
        "price_in_per_mtok_usd": 0,
        "price_out_per_mtok_usd": 0,
        **fields,
    }
    lines = [
        f"{key} = {str(value).lower() if isinstance(value, bool) else repr(value)}"
        for key, value in base.items()
    ]
    return '\n[llm."test/profile"]\n' + "\n".join(lines).replace("'", '"') + "\n"


def test_temperature_without_sampling_params_is_rejected(tmp_path: Path) -> None:
    message = _error_for(tmp_path, _default_toml() + _llm_profile_table(temperature=0.2))

    assert "temperature requires sampling_params = true" in message


def test_temperature_with_sampling_params_is_accepted() -> None:
    text = _default_toml() + _llm_profile_table(sampling_params=True, temperature=0.2)

    catalog = parse_catalog(text, source="test")

    assert catalog.llm["test/profile"].temperature == 0.2


def test_thinking_off_above_high_effort_is_rejected(tmp_path: Path) -> None:
    message = _error_for(
        tmp_path, _default_toml() + _llm_profile_table(thinking="between_tools", effort="xhigh")
    )

    assert "only works with effort 'high' or below" in message


def test_unknown_refusal_fallback_value_is_rejected(tmp_path: Path) -> None:
    message = _error_for(tmp_path, _default_toml() + _llm_profile_table(refusal_fallback="auto"))

    assert 'llm."test/profile".refusal_fallback' in message


def test_models_file_override_replaces_the_whole_catalog(tmp_path: Path) -> None:
    text = _set_role(_default_toml(), "asr.batch", "openai/gpt-transcribe")
    path = _write_catalog(tmp_path, text)

    catalog = load_catalog(_settings(models_file=str(path)), today=TODAY)

    assert catalog.roles["asr.batch"] == "openai/gpt-transcribe"


def test_model_roles_override_switches_individual_roles() -> None:
    catalog = load_catalog(
        _settings(model_roles={"asr.realtime": "openai/gpt-live-transcribe"}), today=TODAY
    )

    assert catalog.roles["asr.realtime"] == "openai/gpt-live-transcribe"
    assert catalog.roles["asr.batch"] == "openai/whisper-1"  # untouched


def test_model_roles_override_is_read_from_the_environment_as_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = _write_catalog(tmp_path, _default_toml())
    monkeypatch.setenv("PERCIVAL_MODELS_FILE", str(path))
    monkeypatch.setenv("PERCIVAL_MODEL_ROLES", '{"asr.batch": "openai/gpt-transcribe"}')

    settings = Settings()
    catalog = load_catalog(settings, today=TODAY)

    assert settings.models_file == str(path)
    assert catalog.roles["asr.batch"] == "openai/gpt-transcribe"


def test_both_overrides_combine(tmp_path: Path) -> None:
    path = _write_catalog(tmp_path, _default_toml())

    catalog = load_catalog(
        _settings(models_file=str(path), model_roles={"asr.batch": "openai/gpt-transcribe"}),
        today=TODAY,
    )

    assert catalog.roles["asr.batch"] == "openai/gpt-transcribe"


def test_default_catalog_toml_ships_inside_the_package() -> None:
    # Same mechanism as the locale JSON packs: a data file inside
    # src/percival/ (hatchling's wheel target includes the whole package).
    data = tomllib.loads(_default_toml())
    assert "roles" in data


# --- validation --------------------------------------------------------------


def _error_for(tmp_path: Path, text: str, **settings: object) -> str:
    path = _write_catalog(tmp_path, text)
    with pytest.raises(ModelCatalogError) as excinfo:
        load_catalog(_settings(models_file=str(path), **settings), today=TODAY)
    return excinfo.value.message


def test_unknown_profile_is_a_readable_error(tmp_path: Path) -> None:
    message = _error_for(tmp_path, _set_role(_default_toml(), "asr.batch", "openai/whisper-2"))

    assert "role 'asr.batch' points at unknown profile 'openai/whisper-2'" in message
    assert "PERCIVAL_MODELS_FILE" in message


def test_unknown_profile_from_role_override_names_the_override(tmp_path: Path) -> None:
    message = _error_for(
        tmp_path, _default_toml(), model_roles={"asr.realtime": "openai/nope"}
    )

    assert "role 'asr.realtime' points at unknown profile 'openai/nope'" in message
    assert "PERCIVAL_MODEL_ROLES" in message


def test_wrong_kind_for_role_is_a_readable_error(tmp_path: Path) -> None:
    message = _error_for(
        tmp_path, _default_toml(), model_roles={"llm.notes": "openai/whisper-1"}
    )

    assert (
        "role 'llm.notes' needs an LLM profile, but 'openai/whisper-1' is an ASR profile"
        in message
    )


def test_asr_role_on_profile_without_its_mode_is_an_error(tmp_path: Path) -> None:
    message = _error_for(
        tmp_path, _default_toml(), model_roles={"asr.batch": "openai/gpt-live-transcribe"}
    )

    assert "role 'asr.batch' needs a profile with mode 'batch'" in message


def test_unknown_provider_is_a_readable_error(tmp_path: Path) -> None:
    text = _replace(
        _default_toml(),
        'provider = "openai"\nmodel = "gpt-transcribe"',
        'provider = "deepgram"\nmodel = "gpt-transcribe"',
    )

    message = _error_for(tmp_path, text)

    assert "asr.\"openai/gpt-transcribe\": unknown provider 'deepgram'" in message


def test_unknown_llm_provider_is_a_readable_error(tmp_path: Path) -> None:
    text = _replace(
        _default_toml(),
        'provider = "anthropic"\nmodel = "claude-opus-5-5"',
        'provider = "acme"\nmodel = "claude-opus-5-5"',
    )

    message = _error_for(tmp_path, text)

    assert "llm.\"anthropic/claude-opus-5-5\": unknown provider 'acme'" in message


def test_missing_required_role_is_a_readable_error(tmp_path: Path) -> None:
    text = _set_role(_default_toml(), "llm.extractor", None)

    message = _error_for(tmp_path, text)

    assert "missing required role 'llm.extractor'" in message


def test_unknown_role_is_a_readable_error(tmp_path: Path) -> None:
    message = _error_for(
        tmp_path, _default_toml(), model_roles={"asr.batchh": "openai/whisper-1"}
    )

    assert "unknown role 'asr.batchh'" in message


def test_every_problem_is_reported_at_once(tmp_path: Path) -> None:
    message = _error_for(
        tmp_path,
        _default_toml(),
        model_roles={"asr.batch": "openai/nope", "llm.notes": "openai/whisper-1"},
    )

    assert "openai/nope" in message
    assert "llm.notes" in message


def test_schema_error_names_the_field(tmp_path: Path) -> None:
    text = _replace(_default_toml(), 'timestamps = "word"', 'timestamps = "words"')

    message = _error_for(tmp_path, text)

    assert 'asr."openai/whisper-1".timestamps' in message


def test_unknown_profile_field_is_rejected(tmp_path: Path) -> None:
    text = _replace(_default_toml(), 'keywords = false', 'keyword = false')

    message = _error_for(tmp_path, text)

    assert "keyword" in message


def test_realtime_profile_without_turn_detection_is_rejected(tmp_path: Path) -> None:
    text = _replace(_default_toml(), 'turn_detection = "server_vad"\n', "")
    text = _replace(text, "vad_threshold = 0.6\n", "")

    message = _error_for(tmp_path, text)

    assert "a realtime profile must set turn_detection" in message


def test_segment_logprob_without_timestamps_is_rejected(tmp_path: Path) -> None:
    text = _replace(_default_toml(), 'timestamps = "word"', 'timestamps = "none"')

    message = _error_for(tmp_path, text)

    assert "segment_logprob" in message


def test_invalid_toml_is_a_readable_error(tmp_path: Path) -> None:
    message = _error_for(tmp_path, "[roles\n")

    assert "not valid TOML" in message


def test_unreadable_models_file_is_a_readable_error(tmp_path: Path) -> None:
    with pytest.raises(ModelCatalogError) as excinfo:
        load_catalog(_settings(models_file=str(tmp_path / "missing.toml")), today=TODAY)

    assert "cannot be read" in excinfo.value.message


def test_profile_key_in_both_tables_is_an_error() -> None:
    text = _default_toml() + (
        '\n[llm."openai/whisper-1"]\nprovider = "openai"\nmodel = "x"\n'
        'structured_output = "json_schema"\nsampling_params = false\nthinking = "none"\n'
        "max_output_tokens = 10\nprice_in_per_mtok_usd = 0\nprice_out_per_mtok_usd = 0\n"
    )
    catalog = parse_catalog(text, source="test")

    problems = catalog_module.catalog_problems(catalog)

    assert any("defined in both [asr] and [llm]" in p for p in problems)


# --- retirement warnings -------------------------------------------------------


def test_no_retirement_warning_more_than_90_days_out(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="percival.aimodels.catalog"):
        load_catalog(_settings(), today=date(2026, 11, 22))  # 96 days before 2027-02-26

    assert not [r for r in caplog.records if "retire" in r.getMessage()]


def test_retirement_warning_within_90_days(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="percival.aimodels.catalog"):
        load_catalog(_settings(), today=date(2026, 11, 28))  # exactly 90 days

    messages = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "'asr.batch'" in m and "openai/whisper-1" in m and "in 90 days" in m for m in messages
    )
    assert any("'asr.realtime'" in m and "gpt-4o-mini-transcribe" in m for m in messages)


def test_retirement_warning_after_shutdown_says_retired() -> None:
    catalog = load_catalog(_settings(), today=TODAY)

    warnings = retirement_warnings(catalog, today=date(2027, 3, 1))

    assert any("retired on 2027-02-26 (3 days ago)" in w for w in warnings)


def test_only_profiles_in_use_warn() -> None:
    catalog = load_catalog(
        _settings(
            model_roles={
                "asr.batch": "openai/gpt-transcribe",
                "asr.realtime": "openai/gpt-live-transcribe",
            }
        ),
        today=TODAY,
    )

    assert retirement_warnings(catalog, today=date(2027, 2, 1)) == []


# --- resolution and the provider registry ---------------------------------------


def test_resolve_returns_the_profile_for_each_role() -> None:
    catalog = load_catalog(_settings(), today=TODAY)

    assert resolve_asr("asr.batch", catalog).key == "openai/whisper-1"
    assert resolve_asr("asr.realtime", catalog).key == "openai/gpt-4o-mini-transcribe"
    assert resolve_llm("llm.extractor", catalog).model == "claude-sonnet-5-5"
    assert resolve_llm("llm.prediagnosis", catalog).model == "claude-opus-5-5"


def test_resolve_rejects_a_profile_of_the_wrong_kind() -> None:
    catalog = ModelCatalog.model_validate(
        {**tomllib.loads(_default_toml()), "roles": {"asr.batch": "anthropic/claude-opus-5-5"}}
    )

    with pytest.raises(ModelCatalogError):
        resolve_asr("asr.batch", catalog)


def test_registry_adapters_match_the_declared_provider_modes() -> None:
    declared = {
        (provider, mode) for provider, modes in ASR_PROVIDER_MODES.items() for mode in modes
    }
    registered = {(p, "batch") for p in registry.BATCH_ADAPTERS} | {
        (p, "realtime") for p in registry.REALTIME_ADAPTERS
    }

    assert registered == declared


def _use_catalog(monkeypatch: pytest.MonkeyPatch, catalog: ModelCatalog) -> None:
    monkeypatch.setattr(catalog_module, "get_catalog", lambda: catalog)


def test_get_asr_batch_builds_the_adapter_for_the_role_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from percival.asr import openai_provider

    monkeypatch.setattr(
        openai_provider, "get_settings", lambda: _settings(OPENAI_API_KEY="sk-test")
    )
    catalog = load_catalog(
        _settings(model_roles={"asr.batch": "openai/gpt-transcribe"}), today=TODAY
    )
    _use_catalog(monkeypatch, catalog)

    provider = registry.get_asr_batch()

    assert provider.name == "openai"
    assert provider.model == "gpt-transcribe"


def test_get_asr_realtime_builds_the_adapter_for_the_role_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from percival.asr import openai_realtime

    monkeypatch.setattr(openai_realtime, "get_settings", lambda: _settings(OPENAI_API_KEY="sk"))
    catalog = load_catalog(
        _settings(model_roles={"asr.realtime": "openai/gpt-live-transcribe"}), today=TODAY
    )
    _use_catalog(monkeypatch, catalog)

    session = registry.get_asr_realtime(language="es", locale="es-CL")

    assert session.model == "gpt-live-transcribe"
    assert session.timing_source == "audio_clock"
    assert session.locale_pack_used == "es-CL"


def test_realtime_availability_needs_format_and_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "get_settings", lambda: _settings(OPENAI_API_KEY="sk"))
    assert registry.realtime_asr_available("pcm16", 24000) is True
    assert registry.realtime_asr_available("opus", 48000) is False

    monkeypatch.setattr(registry, "get_settings", lambda: _settings(OPENAI_API_KEY=""))
    assert registry.realtime_asr_available("pcm16", 24000) is False
