"""LLM provider registry (percival.llm.registry): role -> profile -> adapter
resolution, the test-substitution helper, the startup check and the
registry/schema provider sync. No network, no keys."""

import tomllib
from importlib import resources

import pytest

from percival.aimodels import ModelCatalog, ModelCatalogError, load_catalog, resolve_llm
from percival.aimodels import catalog as catalog_module
from percival.aimodels.schema import LLM_PROVIDERS, ROLE_REQUIREMENTS
from percival.config import Settings
from percival.llm import anthropic_provider, registry
from percival.llm.anthropic_provider import AnthropicLLMProvider
from percival.llm.base import LLMCredentialsError
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.openai_provider import OpenAILLMProvider
from percival.llm.prompts import SMOKE_PROMPT, SmokeReply
from percival.llm.registry import (
    LLM_ADAPTERS,
    LLM_ROLES,
    get_llm,
    llm_role_problems,
    override_llm,
    validate_llm_roles,
)

_EXTRA_PROFILES = """
[llm."fake/demo"]
provider = "fake"
model = "fake-demo"
structured_output = "json_schema"
sampling_params = false
thinking = "none"
max_output_tokens = 1000
price_in_per_mtok_usd = 0
price_out_per_mtok_usd = 0

[llm."openai/test-model"]
provider = "openai"
model = "test-model"
structured_output = "json_schema"
sampling_params = false
thinking = "none"
effort = "medium"
max_output_tokens = 1000
refusal_fallback = "default"
price_in_per_mtok_usd = 1
price_out_per_mtok_usd = 4
"""


def _catalog(**roles: str) -> ModelCatalog:
    text = resources.files("percival.aimodels").joinpath("default_models.toml").read_text("utf-8")
    data = tomllib.loads(text + _EXTRA_PROFILES)
    data["roles"] = {**data["roles"], **{k.replace("_", "."): v for k, v in roles.items()}}
    return ModelCatalog.model_validate(data)


def _use_catalog(monkeypatch: pytest.MonkeyPatch, catalog: ModelCatalog) -> None:
    monkeypatch.setattr(catalog_module, "get_catalog", lambda: catalog)


def test_registry_adapters_match_the_declared_llm_providers() -> None:
    assert set(LLM_ADAPTERS) == set(LLM_PROVIDERS)


def test_llm_roles_match_the_catalog_role_requirements() -> None:
    assert set(LLM_ROLES) == {r for r, req in ROLE_REQUIREMENTS.items() if req.kind == "llm"}


def test_get_llm_builds_the_adapter_for_each_role_profile_without_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        anthropic_provider, "get_settings", lambda: Settings(ANTHROPIC_API_KEY=None)
    )
    catalog = load_catalog(Settings())
    _use_catalog(monkeypatch, catalog)

    for role in LLM_ROLES:
        provider = get_llm(role)
        assert isinstance(provider, AnthropicLLMProvider)
        assert provider.profile == resolve_llm(role, catalog)
        assert provider.model == resolve_llm(role, catalog).model


async def test_without_a_key_get_llm_works_and_the_first_call_fails_readably(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        anthropic_provider, "get_settings", lambda: Settings(ANTHROPIC_API_KEY=None)
    )

    provider = get_llm("llm.classifier")

    with pytest.raises(LLMCredentialsError, match="ANTHROPIC_API_KEY"):
        await provider.complete_structured(
            prompt=SMOKE_PROMPT, variables={"word": "x"}, schema=SmokeReply
        )


def test_roles_pointed_at_other_providers_get_their_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use_catalog(
        monkeypatch, _catalog(llm_notes="fake/demo", llm_templates="openai/test-model")
    )

    notes = get_llm("llm.notes")
    templates = get_llm("llm.templates")

    assert isinstance(notes, FakeLLMProvider)
    assert notes.profile.key == "fake/demo"
    assert isinstance(templates, OpenAILLMProvider)
    assert templates.model == "test-model"


async def test_override_llm_substitutes_every_llm_role() -> None:
    fake = FakeLLMProvider({"percival.smoke": SmokeReply(ok=True, echo="x")})

    with override_llm(fake) as provider:
        assert provider is fake
        assert all(get_llm(role) is fake for role in LLM_ROLES)
        result = await get_llm("llm.extractor").complete_structured(
            prompt=SMOKE_PROMPT, variables={"word": "x"}, schema=SmokeReply
        )

    assert result.output.echo == "x"
    assert not isinstance(get_llm("llm.extractor"), FakeLLMProvider)


def test_override_llm_for_named_roles_only() -> None:
    fake = FakeLLMProvider()

    with override_llm(fake, "llm.extractor", "llm.notes"):
        assert get_llm("llm.extractor") is fake
        assert get_llm("llm.notes") is fake
        assert not isinstance(get_llm("llm.classifier"), FakeLLMProvider)


def test_nested_overrides_restore_in_order_even_after_an_error() -> None:
    outer, inner = FakeLLMProvider(), FakeLLMProvider()

    with override_llm(outer):
        with pytest.raises(RuntimeError), override_llm(inner, "llm.notes"):
            assert get_llm("llm.notes") is inner
            raise RuntimeError("boom")
        assert get_llm("llm.notes") is outer

    assert not isinstance(get_llm("llm.notes"), FakeLLMProvider)


def test_override_llm_rejects_non_llm_roles() -> None:
    with pytest.raises(ValueError, match=r"asr\.batch"), override_llm(
        FakeLLMProvider(), "asr.batch"  # type: ignore[arg-type]
    ):
        pass


def test_default_catalog_passes_the_startup_check_without_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(ANTHROPIC_API_KEY=None))

    validate_llm_roles(load_catalog(Settings()))  # does not raise


def test_startup_check_fails_when_a_provider_has_no_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        registry, "LLM_ADAPTERS", {k: v for k, v in LLM_ADAPTERS.items() if k != "anthropic"}
    )

    with pytest.raises(ModelCatalogError) as excinfo:
        validate_llm_roles(load_catalog(Settings()))

    message = excinfo.value.message
    assert "role 'llm.extractor'" in message
    assert "provider 'anthropic' has no LLM adapter registered" in message


def test_startup_check_rejects_a_refusal_fallback_the_provider_lacks() -> None:
    problems = llm_role_problems(_catalog(llm_notes="openai/test-model"))

    assert problems == [
        'llm."openai/test-model": provider "openai" has no server-side refusal fallback; '
        'set refusal_fallback = "off"'
    ]


def test_create_app_runs_the_llm_startup_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from percival.app import create_app

    monkeypatch.setattr(registry, "LLM_ADAPTERS", {})

    with pytest.raises(ModelCatalogError, match="LLM roles cannot be served"):
        create_app()


def test_credentials_configured_reflects_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "get_settings", lambda: Settings(ANTHROPIC_API_KEY="sk-ant"))
    assert registry.llm_credentials_configured("llm.notes") is True

    monkeypatch.setattr(registry, "get_settings", lambda: Settings(ANTHROPIC_API_KEY=None))
    assert registry.llm_credentials_configured("llm.notes") is False

    with override_llm(FakeLLMProvider(), "llm.notes"):
        assert registry.llm_credentials_configured("llm.notes") is True
