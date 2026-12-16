"""LLM layer (docs/plans/2026-11-22-v1-plan.md WP1): one structured-completion
interface over Anthropic, OpenAI and a deterministic fake backend. Pipeline
code asks for a role (get_llm("llm.extractor")) and a registered prompt
(PromptRef); it never names a model or holds prompt text."""

from percival.llm.base import (
    LLMCredentialsError,
    LLMProvider,
    LLMProviderError,
    LLMRateLimitError,
    LLMRefusalError,
    LLMResult,
    LLMSchemaValidationError,
    LLMTransportError,
    LLMTruncatedError,
    LLMUsage,
    estimate_cost_usd,
)
from percival.llm.prompts import (
    PromptError,
    PromptRef,
    get_prompt,
    latest_prompt,
    register_prompt,
    render_prompt,
)
from percival.llm.registry import get_llm, override_llm, validate_llm_roles

__all__ = [
    "LLMCredentialsError",
    "LLMProvider",
    "LLMProviderError",
    "LLMRateLimitError",
    "LLMRefusalError",
    "LLMResult",
    "LLMSchemaValidationError",
    "LLMTransportError",
    "LLMTruncatedError",
    "LLMUsage",
    "PromptError",
    "PromptRef",
    "estimate_cost_usd",
    "get_llm",
    "get_prompt",
    "latest_prompt",
    "override_llm",
    "register_prompt",
    "render_prompt",
    "validate_llm_roles",
]
