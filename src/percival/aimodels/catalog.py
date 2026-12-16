"""Model catalog loading, validation and role resolution --
docs/plans/2026-11-22-v1-plan.md section 3.2-3.3.

Sources, in order:
  1. the packaged `default_models.toml`, or the full replacement file named by
     PERCIVAL_MODELS_FILE (production mounts one next to .env.prod);
  2. PERCIVAL_MODEL_ROLES, a JSON object of role -> profile key applied on top
     of the file's [roles] table, for a quick switch without editing a file.

The resolved catalog is cached per process (get_catalog): swapping a model
means editing the catalog and restarting the API and worker, per the swap
runbook in the plan. Startup calls get_catalog() so a broken catalog fails the
boot with a readable error rather than the first transcription.
"""

import logging
import tomllib
from collections.abc import Mapping
from datetime import date
from functools import lru_cache
from importlib import resources
from pathlib import Path

from fastapi import status
from pydantic import ValidationError

from percival.aimodels.schema import (
    ASR_PROVIDER_MODES,
    LLM_PROVIDERS,
    NON_PRODUCTION_PROVIDERS,
    ROLE_REQUIREMENTS,
    ASRProfile,
    ASRRole,
    LLMProfile,
    LLMRole,
    ModelCatalog,
)
from percival.config import Settings, get_settings
from percival.errors import PercivalError

logger = logging.getLogger(__name__)

_DATA_ANCHOR = "percival.aimodels"
DEFAULT_CATALOG_FILENAME = "default_models.toml"
RETIREMENT_WARNING_DAYS = 90


class ModelCatalogError(PercivalError):
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    code = "model_catalog_invalid"


def _format_loc(loc: tuple[int | str, ...]) -> str:
    parts: list[str] = []
    for item in loc:
        text = str(item)
        parts.append(f'"{text}"' if ("/" in text or "." in text) else text)
    return ".".join(parts)


def _problems_error(source: str, problems: list[str]) -> ModelCatalogError:
    lines = "\n".join(f"  - {p}" for p in problems)
    return ModelCatalogError(f"Model catalog ({source}) is invalid:\n{lines}")


def _read_catalog_text(settings: Settings) -> tuple[str, str]:
    """Returns (toml text, human-readable source description)."""
    if settings.models_file:
        path = Path(settings.models_file)
        source = f"PERCIVAL_MODELS_FILE={path}"
        try:
            return path.read_text(encoding="utf-8"), source
        except OSError as exc:
            raise ModelCatalogError(f"Model catalog ({source}) cannot be read: {exc}") from exc
    text = resources.files(_DATA_ANCHOR).joinpath(DEFAULT_CATALOG_FILENAME).read_text("utf-8")
    return text, f"packaged {DEFAULT_CATALOG_FILENAME}"


def parse_catalog(text: str, *, source: str) -> ModelCatalog:
    """TOML text -> schema-valid ModelCatalog (role checks not applied yet)."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ModelCatalogError(f"Model catalog ({source}) is not valid TOML: {exc}") from exc
    try:
        return ModelCatalog.model_validate(data)
    except ValidationError as exc:
        problems = [f"{_format_loc(err['loc'])}: {err['msg']}" for err in exc.errors()]
        raise _problems_error(source, problems) from exc


def apply_role_overrides(catalog: ModelCatalog, overrides: Mapping[str, str]) -> ModelCatalog:
    if not overrides:
        return catalog
    return catalog.model_copy(update={"roles": {**catalog.roles, **overrides}})


def catalog_problems(catalog: ModelCatalog) -> list[str]:
    """Every reason this catalog cannot serve the pipeline, as readable lines
    (empty when it is valid)."""
    problems: list[str] = []

    clashing = sorted(set(catalog.asr) & set(catalog.llm))
    for key in clashing:
        problems.append(f"profile key {key!r} is defined in both [asr] and [llm]")

    for key, asr_profile in catalog.asr.items():
        known_modes = ASR_PROVIDER_MODES.get(asr_profile.provider)
        if known_modes is None:
            problems.append(
                f'asr."{key}": unknown provider {asr_profile.provider!r} '
                f"(known ASR providers: {', '.join(sorted(ASR_PROVIDER_MODES))})"
            )
            continue
        unsupported = sorted(set(asr_profile.modes) - known_modes)
        if unsupported:
            problems.append(
                f'asr."{key}": provider {asr_profile.provider!r} has no adapter for '
                f"mode(s) {', '.join(unsupported)}"
            )
    for key, llm_profile in catalog.llm.items():
        if llm_profile.provider not in LLM_PROVIDERS:
            problems.append(
                f'llm."{key}": unknown provider {llm_profile.provider!r} '
                f"(known LLM providers: {', '.join(sorted(LLM_PROVIDERS))})"
            )

    for role in sorted(set(catalog.roles) - set(ROLE_REQUIREMENTS)):
        problems.append(
            f"unknown role {role!r} (known roles: {', '.join(sorted(ROLE_REQUIREMENTS))})"
        )
    for role in sorted(set(ROLE_REQUIREMENTS) - set(catalog.roles)):
        problems.append(f"missing required role {role!r}")

    for role, requirement in ROLE_REQUIREMENTS.items():
        profile_key = catalog.roles.get(role)
        if profile_key is None:
            continue
        own_table = catalog.asr if requirement.kind == "asr" else catalog.llm
        other_table = catalog.llm if requirement.kind == "asr" else catalog.asr
        if profile_key not in own_table:
            if profile_key in other_table:
                other_kind = "LLM" if requirement.kind == "asr" else "ASR"
                problems.append(
                    f"role {role!r} needs an {requirement.kind.upper()} profile, but "
                    f"{profile_key!r} is an {other_kind} profile"
                )
            else:
                known = ", ".join(sorted(own_table)) or "none"
                problems.append(
                    f"role {role!r} points at unknown profile {profile_key!r} "
                    f"(known {requirement.kind.upper()} profiles: {known})"
                )
            continue
        if requirement.mode is not None:
            asr_profile = catalog.asr[profile_key]
            if requirement.mode not in asr_profile.modes:
                problems.append(
                    f"role {role!r} needs a profile with mode {requirement.mode!r}, but "
                    f"{profile_key!r} only supports {', '.join(asr_profile.modes)}"
                )
    return problems


def _non_production_message(role: str, profile: ASRProfile | LLMProfile) -> str:
    return (
        f"role {role!r} uses profile {profile.key!r}, whose provider {profile.provider!r} "
        "returns scripted output for development and tests only; it cannot be selected "
        "when PERCIVAL_ENV=prod (point the role at a real profile)"
    )


def production_problems(catalog: ModelCatalog) -> list[str]:
    """Roles served by a development-only provider (NON_PRODUCTION_PROVIDERS).
    Only checked when the environment is production."""
    problems: list[str] = []
    for role in sorted(catalog.roles):
        key = catalog.roles[role]
        profile: ASRProfile | LLMProfile | None = catalog.asr.get(key) or catalog.llm.get(key)
        if profile is not None and profile.provider in NON_PRODUCTION_PROVIDERS:
            problems.append(_non_production_message(role, profile))
    return problems


def _refuse_in_production[P: (ASRProfile, LLMProfile)](role: str, profile: P) -> P:
    if profile.provider in NON_PRODUCTION_PROVIDERS and get_settings().is_production:
        raise ModelCatalogError(f"Model catalog: {_non_production_message(role, profile)}.")
    return profile


def retirement_warnings(catalog: ModelCatalog, *, today: date) -> list[str]:
    """One line per role whose profile the vendor retires within
    RETIREMENT_WARNING_DAYS (or has already retired)."""
    warnings: list[str] = []
    for role in sorted(catalog.roles):
        key = catalog.roles[role]
        profile: ASRProfile | LLMProfile | None = catalog.asr.get(key) or catalog.llm.get(key)
        if profile is None or profile.retires_on is None:
            continue
        days_left = (profile.retires_on - today).days
        if days_left < 0:
            warnings.append(
                f"role {role!r} uses profile {key!r}, which the vendor retired on "
                f"{profile.retires_on.isoformat()} ({-days_left} days ago)"
            )
        elif days_left <= RETIREMENT_WARNING_DAYS:
            warnings.append(
                f"role {role!r} uses profile {key!r}, which the vendor retires on "
                f"{profile.retires_on.isoformat()} (in {days_left} days)"
            )
    return warnings


def load_catalog(settings: Settings | None = None, *, today: date | None = None) -> ModelCatalog:
    """Reads, overrides and validates the catalog. Raises ModelCatalogError
    listing every problem found; logs a warning per role whose profile is
    near (or past) its retirement date."""
    settings = settings if settings is not None else get_settings()
    text, source = _read_catalog_text(settings)
    catalog = parse_catalog(text, source=source)
    if settings.model_roles:
        source = f"{source} + PERCIVAL_MODEL_ROLES"
        catalog = apply_role_overrides(catalog, settings.model_roles)

    problems = catalog_problems(catalog)
    if settings.is_production:
        problems += production_problems(catalog)
    if problems:
        raise _problems_error(source, problems)

    for line in retirement_warnings(catalog, today=today or date.today()):
        logger.warning("Model retirement: %s", line)
    return catalog


@lru_cache(maxsize=1)
def get_catalog() -> ModelCatalog:
    return load_catalog()


def _profile_key(catalog: ModelCatalog, role: str) -> str:
    try:
        return catalog.roles[role]
    except KeyError:
        raise ModelCatalogError(f"Model catalog has no profile for role {role!r}.") from None


def resolve_asr(role: ASRRole, catalog: ModelCatalog | None = None) -> ASRProfile:
    catalog = catalog if catalog is not None else get_catalog()
    key = _profile_key(catalog, role)
    profile = catalog.asr.get(key)
    if profile is None:
        raise ModelCatalogError(f"Role {role!r} points at {key!r}, which is not an ASR profile.")
    return _refuse_in_production(role, profile)


def resolve_llm(role: LLMRole, catalog: ModelCatalog | None = None) -> LLMProfile:
    catalog = catalog if catalog is not None else get_catalog()
    key = _profile_key(catalog, role)
    profile = catalog.llm.get(key)
    if profile is None:
        raise ModelCatalogError(f"Role {role!r} points at {key!r}, which is not an LLM profile.")
    return _refuse_in_production(role, profile)
