"""Model catalog schema -- docs/plans/2026-11-22-v1-plan.md section 3.

The catalog maps each pipeline *role* to a model *profile*. A profile
declares what the model can do (timestamps, confidence, turn detection,
keyword boosting, structured-output mode, sampling support, ...); adapters
branch on those capability fields, never on the model name, so a new model
with different behaviour is a new profile rather than a code change.
"""

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ProfileKind = Literal["asr", "llm"]
ASRMode = Literal["batch", "realtime"]

ASRRole = Literal["asr.batch", "asr.realtime"]
LLMRole = Literal[
    "llm.classifier",
    "llm.extractor",
    "llm.notes",
    "llm.templates",
    "llm.prediagnosis",
]
Role = ASRRole | LLMRole


class RoleRequirement(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: ProfileKind
    # ASR roles also need the profile to support a specific mode.
    mode: ASRMode | None = None


# Every role the pipeline asks for. All are required in a catalog: a full
# replacement file (PERCIVAL_MODELS_FILE) starts from a copy of the default.
ROLE_REQUIREMENTS: dict[str, RoleRequirement] = {
    "asr.batch": RoleRequirement(kind="asr", mode="batch"),
    "asr.realtime": RoleRequirement(kind="asr", mode="realtime"),
    "llm.classifier": RoleRequirement(kind="llm"),
    "llm.extractor": RoleRequirement(kind="llm"),
    "llm.notes": RoleRequirement(kind="llm"),
    "llm.templates": RoleRequirement(kind="llm"),
    "llm.prediagnosis": RoleRequirement(kind="llm"),
}

# Provider names a profile may reference, i.e. the providers that have an
# adapter registered. For ASR, the set of modes each provider's adapters
# implement; percival.asr.registry must provide exactly these, and
# percival.llm.registry exactly LLM_PROVIDERS (tests/test_aimodels_catalog.py
# and tests/test_llm_registry.py check both).
ASR_PROVIDER_MODES: dict[str, frozenset[ASRMode]] = {
    "openai": frozenset({"batch", "realtime"}),
    # Scripted, deterministic, no network (percival/asr/fake_provider.py).
    "fake": frozenset({"batch", "realtime"}),
}
LLM_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai", "fake"})

# Providers for development and tests only: their output is scripted, not a
# model's. A role pointing at one of their profiles is refused when
# PERCIVAL_ENV=prod -- at startup (catalog.load_catalog) and again whenever
# a role is resolved (catalog.resolve_asr / resolve_llm).
NON_PRODUCTION_PROVIDERS: frozenset[str] = frozenset({"fake"})


def _blank_to_none(value: Any) -> Any:
    # The catalog writes "no date" as "" (TOML has no null).
    if isinstance(value, str) and not value.strip():
        return None
    return value


class _ProfileBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # The profile's table key, e.g. "openai/whisper-1". Filled in by the
    # catalog from the TOML table name, never written in the table itself.
    key: str = ""
    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    # ISO date the vendor has announced a shutdown for; None when none is.
    retires_on: date | None = None
    # ISO date of the last passing scripts/smoke_models.py run; None = never.
    verified_live: date | None = None

    @field_validator("retires_on", "verified_live", mode="before")
    @classmethod
    def _blank_dates(cls, value: Any) -> Any:
        return _blank_to_none(value)


class ASRProfile(_ProfileBase):
    modes: list[ASRMode] = Field(min_length=1)
    # What the provider returns alongside the text.
    timestamps: Literal["none", "segment", "word"]
    confidence: Literal["none", "segment_logprob", "token_logprobs"]
    # Native literal-term field (drug brands go here instead of the prompt).
    keywords: bool = False
    # glossary = bare comma-separated term list; instruction = one short
    # natural-language sentence; none = no prompt at all.
    prompt_style: Literal["glossary", "instruction", "none"]
    # Singular ISO-639-1 `language` string vs plural `languages` array.
    language_param: Literal["language", "languages"]
    # Realtime only. server_vad = the provider detects turns; client_commit =
    # the bridge runs its own voice-activity detector and commits each turn.
    turn_detection: Literal["server_vad", "client_commit"] | None = None
    # server_vad: the provider's 0-1 activation threshold. Left out of the
    # session config when unset (provider default).
    vad_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    # Silence that ends a turn, in ms: sent to the provider for server_vad,
    # used by the bridge-side detector for client_commit (700 when unset).
    vad_silence_ms: int | None = Field(default=None, gt=0)
    price_per_minute_usd: float = Field(ge=0.0)

    @model_validator(mode="after")
    def _check_capabilities(self) -> "ASRProfile":
        if len(set(self.modes)) != len(self.modes):
            raise ValueError("modes must not repeat a mode")
        if "realtime" in self.modes and self.turn_detection is None:
            raise ValueError("a realtime profile must set turn_detection")
        if self.vad_threshold is not None and self.turn_detection != "server_vad":
            raise ValueError("vad_threshold only applies to turn_detection = 'server_vad'")
        if self.confidence == "segment_logprob" and self.timestamps == "none":
            # Segment log-probabilities come from the timestamped (verbose)
            # response; a text-only response has no segments to read them from.
            raise ValueError("confidence 'segment_logprob' requires timestamps other than 'none'")
        return self


# Cache pricing when a profile does not state its own: reads at 0.1x and
# (5-minute) writes at 1.25x the input price, the usual vendor rate card.
DEFAULT_CACHE_READ_PRICE_FACTOR = 0.1
DEFAULT_CACHE_WRITE_PRICE_FACTOR = 1.25


class LLMProfile(_ProfileBase):
    # json_schema = native structured outputs (response format); strict_tool =
    # one strict tool the model is asked to call (tool_choice auto);
    # forced_tool = the same tool, forced (only for models that still allow
    # a forced tool_choice).
    structured_output: Literal["json_schema", "strict_tool", "forced_tool"]
    # False = never send temperature/top_p/top_k (the 5.5 tiers reject them).
    sampling_params: bool
    # Sent only when sampling_params is true (validated below); unset = the
    # provider's default.
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    # What the adapter sends as the thinking setting:
    #   adaptive      {"type": "adaptive"}
    #   disabled      {"type": "disabled"} (models that accept turning it off)
    #   between_tools {"type": "between_tools"} (a model's lowest setting where
    #                 "disabled" is rejected)
    #   none          no thinking parameter at all (the provider's default, or
    #                 a provider without the parameter)
    thinking: Literal["adaptive", "disabled", "between_tools", "none"]
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    max_output_tokens: int = Field(gt=0)
    # Server-side refusal fallback. "default" = the provider re-runs a
    # policy-declined request on its recommended fallback model inside the
    # same call (the result records the model that actually answered);
    # "off" = a refusal is returned as an error.
    refusal_fallback: Literal["off", "default"] = "off"
    price_in_per_mtok_usd: float = Field(ge=0.0)
    price_out_per_mtok_usd: float = Field(ge=0.0)
    # Unset = DEFAULT_CACHE_*_PRICE_FACTOR x the input price.
    price_cache_read_per_mtok_usd: float | None = Field(default=None, ge=0.0)
    price_cache_write_per_mtok_usd: float | None = Field(default=None, ge=0.0)

    @property
    def cache_read_price_per_mtok_usd(self) -> float:
        if self.price_cache_read_per_mtok_usd is not None:
            return self.price_cache_read_per_mtok_usd
        return self.price_in_per_mtok_usd * DEFAULT_CACHE_READ_PRICE_FACTOR

    @property
    def cache_write_price_per_mtok_usd(self) -> float:
        if self.price_cache_write_per_mtok_usd is not None:
            return self.price_cache_write_per_mtok_usd
        return self.price_in_per_mtok_usd * DEFAULT_CACHE_WRITE_PRICE_FACTOR

    @model_validator(mode="after")
    def _check_capabilities(self) -> "LLMProfile":
        if self.temperature is not None and not self.sampling_params:
            raise ValueError("temperature requires sampling_params = true")
        if self.thinking in ("disabled", "between_tools") and self.effort in ("xhigh", "max"):
            # Every model that accepts turning thinking off rejects it above
            # effort "high" with a 400.
            raise ValueError(
                f"thinking = {self.thinking!r} only works with effort 'high' or below"
            )
        return self


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    roles: dict[str, str]
    asr: dict[str, ASRProfile] = Field(default_factory=dict)
    llm: dict[str, LLMProfile] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _inject_profile_keys(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for table in ("asr", "llm"):
            profiles = out.get(table)
            if isinstance(profiles, dict):
                out[table] = {
                    key: ({**value, "key": key} if isinstance(value, dict) else value)
                    for key, value in profiles.items()
                }
        return out
