"""Model catalog: every AI model Percival uses is chosen by configuration
(docs/plans/2026-11-22-v1-plan.md section 3). Pipeline code asks for a role
and gets a profile; it never names a model."""

from percival.aimodels.catalog import (
    ModelCatalogError,
    get_catalog,
    load_catalog,
    resolve_asr,
    resolve_llm,
)
from percival.aimodels.schema import ASRProfile, ASRRole, LLMProfile, LLMRole, ModelCatalog

__all__ = [
    "ASRProfile",
    "ASRRole",
    "LLMProfile",
    "LLMRole",
    "ModelCatalog",
    "ModelCatalogError",
    "get_catalog",
    "load_catalog",
    "resolve_asr",
    "resolve_llm",
]
