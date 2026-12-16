"""Scripted, deterministic stand-ins for the AI models -- development, tests
and the no-keys demo only (scripts/demo_pipeline.py). Nothing here is a
model: the content is written by hand and shows the pipeline's plumbing
(storage, provenance, flags, sign-off, usage), never model quality. The
providers built on it (asr provider "fake", llm provider "fake") refuse to
resolve when PERCIVAL_ENV=prod (aimodels.schema.NON_PRODUCTION_PROVIDERS)."""
