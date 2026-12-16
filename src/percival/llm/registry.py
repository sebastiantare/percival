"""LLM provider registry -- docs/plans/2026-11-22-v1-plan.md section 3.3
rule 2: get_llm(role) is the only way pipeline code obtains an LLM. It
resolves the role through the model catalog (percival.aimodels) and builds
the adapter registered here for the profile's provider, handing it the
profile.

Adding a provider is one adapter class plus one entry in LLM_ADAPTERS and in
aimodels.schema.LLM_PROVIDERS (tests/test_llm_registry.py checks they agree).

Missing API keys fail at the first call, not at import, startup or
get_llm(), so the API boots without every provider's key.
validate_llm_roles() is the startup check (API and worker): every LLM role
resolves to a profile whose provider has a registered adapter that can serve
it -- no keys needed.

Tests substitute a provider without touching the environment:

    with override_llm(FakeLLMProvider({...})):            # every LLM role
        ...
    with override_llm(fake, "llm.extractor"):              # just these roles
        ...

The substitution is process-wide (not per task), so it also reaches code
running on another thread such as FastAPI's TestClient; it is undone when
the block exits, nested blocks included.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import cast, get_args

from percival.aimodels import LLMProfile, LLMRole, ModelCatalog, ModelCatalogError, resolve_llm
from percival.aimodels import catalog as catalog_module
from percival.config import get_settings
from percival.llm.anthropic_provider import AnthropicLLMProvider
from percival.llm.base import LLMProvider
from percival.llm.fake_provider import FakeLLMProvider
from percival.llm.openai_provider import OpenAILLMProvider

LLM_ROLES: tuple[LLMRole, ...] = cast("tuple[LLMRole, ...]", get_args(LLMRole))


def _no_problems(profile: LLMProfile) -> list[str]:
    return []


def _openai_profile_problems(profile: LLMProfile) -> list[str]:
    if profile.refusal_fallback != "off":
        return [
            f'llm."{profile.key}": provider "openai" has no server-side refusal fallback; '
            'set refusal_fallback = "off"'
        ]
    return []


def _scripted_fake(profile: LLMProfile) -> LLMProvider:
    """The fake backend selected through the catalog (provider "fake"): it
    answers the pipeline's prompts with the scripted synthetic consultation
    (fakes/llm_scripts.py), so the stack runs with no API key. Imported
    here, not at module load: the scripts import the extraction and note
    prompt modules. Never reachable when PERCIVAL_ENV=prod (resolve_llm
    refuses the profile first)."""
    from percival.fakes.llm_scripts import scripted_consultation_scripts

    return FakeLLMProvider(scripted_consultation_scripts(), profile=profile)


@dataclass(frozen=True)
class LLMAdapter:
    create: Callable[[LLMProfile], LLMProvider]
    credentials_configured: Callable[[], bool]
    # Reasons this adapter cannot serve a profile, checked at startup.
    profile_problems: Callable[[LLMProfile], list[str]] = field(default=_no_problems)


LLM_ADAPTERS: dict[str, LLMAdapter] = {
    "anthropic": LLMAdapter(
        create=lambda profile: AnthropicLLMProvider(profile=profile),
        credentials_configured=lambda: bool(get_settings().anthropic_api_key),
    ),
    "openai": LLMAdapter(
        create=lambda profile: OpenAILLMProvider(profile=profile),
        credentials_configured=lambda: bool(get_settings().openai_api_key),
        profile_problems=_openai_profile_problems,
    ),
    "fake": LLMAdapter(
        create=_scripted_fake,
        credentials_configured=lambda: True,
    ),
}

_overrides: dict[str, LLMProvider] = {}


def _adapter(profile: LLMProfile) -> LLMAdapter:
    adapter = LLM_ADAPTERS.get(profile.provider)
    if adapter is None:
        raise ModelCatalogError(
            f"No LLM adapter is registered for provider {profile.provider!r} "
            f"(profile {profile.key!r})."
        )
    return adapter


def get_llm(role: LLMRole) -> LLMProvider:
    """The provider for an LLM role (llm.classifier, llm.extractor, ...)."""
    override = _overrides.get(role)
    if override is not None:
        return override
    profile = resolve_llm(role)
    return _adapter(profile).create(profile)


def llm_credentials_configured(role: LLMRole) -> bool:
    """Whether the role's provider has its API key configured (no call made)."""
    if role in _overrides:
        return True
    return _adapter(resolve_llm(role)).credentials_configured()


@contextmanager
def override_llm(provider: LLMProvider, *roles: LLMRole) -> Iterator[LLMProvider]:
    """Within the block, get_llm() returns `provider` for `roles` (every
    LLM role when none are given)."""
    targets = roles or LLM_ROLES
    unknown = sorted(set(targets) - set(LLM_ROLES))
    if unknown:
        raise ValueError(f"Not LLM roles: {', '.join(unknown)}")
    saved = dict(_overrides)
    _overrides.update(dict.fromkeys(targets, provider))
    try:
        yield provider
    finally:
        _overrides.clear()
        _overrides.update(saved)


def llm_role_problems(catalog: ModelCatalog) -> list[str]:
    problems: list[str] = []
    for role in LLM_ROLES:
        try:
            profile = resolve_llm(role, catalog)
        except ModelCatalogError as exc:
            problems.append(exc.message)
            continue
        adapter = LLM_ADAPTERS.get(profile.provider)
        if adapter is None:
            problems.append(
                f"role {role!r} uses profile {profile.key!r}, whose provider "
                f"{profile.provider!r} has no LLM adapter registered "
                f"(registered: {', '.join(sorted(LLM_ADAPTERS))})"
            )
            continue
        problems.extend(adapter.profile_problems(profile))
    return sorted(set(problems))


def validate_llm_roles(catalog: ModelCatalog | None = None) -> None:
    """Startup check: raises ModelCatalogError listing every LLM role that
    cannot be served. Needs no API keys."""
    problems = llm_role_problems(
        catalog if catalog is not None else catalog_module.get_catalog()
    )
    if problems:
        lines = "\n".join(f"  - {p}" for p in problems)
        raise ModelCatalogError(f"LLM roles cannot be served:\n{lines}")
