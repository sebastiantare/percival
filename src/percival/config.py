from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PERCIVAL_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    env: str = "dev"
    api_title: str = "Percival API"
    api_version: str = "0.1.0"

    database_url: str = "postgresql+asyncpg://percival:percival@127.0.0.1:55432/percival"
    redis_url: str = "redis://127.0.0.1:56379/0"

    s3_endpoint: str = "http://127.0.0.1:59000"
    s3_access_key: str = "percival"
    s3_secret_key: str = "percival-dev-secret"
    s3_bucket_audio: str = "percival-audio"

    # Auth
    api_key_prefix: str = "pcv"

    # Production CORS allow-list (app.py). Dev uses a wildcard instead; outside
    # dev, browser clients are blocked entirely unless their origin is listed
    # here. Env format is a JSON array:
    #   PERCIVAL_CORS_ALLOWED_ORIGINS=["https://app.example.com"]
    cors_allowed_origins: list[str] = []

    # Audio ingestion (specs/audio-ingestion: Batch audio upload)
    max_audio_upload_bytes: int = 500 * 1024 * 1024  # 500 MB; see storage.py note
    # on why this is a size proxy rather than a true duration check.

    # Real-time streaming (specs/audio-ingestion: Disconnect resilience)
    stream_idle_timeout_seconds: float = 15 * 60  # spec default: 15 minutes

    # Audio retention (specs/compliance-security: Configurable audio
    # non-retention). This TTL is a *backstop*, not the primary deletion
    # path -- under the default `discard` policy, audio is explicitly
    # deleted as soon as a transcript finalizes (M1/M2's job to wire once
    # transcription exists); this lifecycle rule guarantees deletion within
    # N days regardless, in case explicit deletion is ever missed.
    transient_audio_ttl_days: int = 2

    # ASR (specs/audio-ingestion: ASR adapter interface; design.md D4).
    # OPENAI_API_KEY has no PERCIVAL_ prefix -- it's a shared dev-provider
    # credential (see design.md D5 environment strategy), not app-specific
    # config, so it's read from the conventional unprefixed env var via
    # validation_alias rather than PERCIVAL_OPENAI_API_KEY.
    openai_api_key: str | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    # Wall-clock limit on one attempt of the batch transcription stage
    # (download, ASR call, persistence; transcripts/jobs.py). The ARQ job
    # timeout is set above it so a slow attempt fails inside the job, where
    # the failure is recorded, rather than being cancelled by the worker.
    transcription_timeout_seconds: float = Field(default=600.0, gt=0)

    # LLM (percival.llm; plan 2026-11-22 WP1). Same unprefixed convention as
    # OPENAI_API_KEY. Neither is needed to boot: a missing key fails the first
    # LLM call with a readable LLMCredentialsError. ANTHROPIC_BASE_URL points
    # the Anthropic backend at an Anthropic-compatible endpoint (dev); unset =
    # the real Anthropic API.
    anthropic_api_key: str | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    anthropic_base_url: str | None = Field(default=None, validation_alias="ANTHROPIC_BASE_URL")

    # Model catalog (percival.aimodels; docs/plans/2026-11-22-v1-plan.md
    # section 3.2). Which model serves each pipeline role is configuration,
    # not code. PERCIVAL_MODELS_FILE: path to a full replacement for the
    # packaged default_models.toml. PERCIVAL_MODEL_ROLES: JSON object of
    # role -> profile key applied on top, e.g.
    #   PERCIVAL_MODEL_ROLES={"asr.realtime": "openai/gpt-live-transcribe"}
    models_file: str | None = None
    model_roles: dict[str, str] = {}

    # Clinical extraction (percival.extraction; plan 2026-11-22 WP2).
    # PERCIVAL_EXTRACTION_AUTO_ENABLED: run extraction automatically once a
    # session's transcript is finalized (batch and realtime). Off = only
    # POST /v1/sessions/{id}/extraction/rerun starts one.
    extraction_auto_enabled: bool = True
    # A fact whose own extraction confidence is below this is flagged
    # needs_review (specs/clinical-extraction: Extraction quality flags).
    extraction_review_confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    # Wall-clock limit on the model call, guided retry included. The ARQ job
    # timeout is set above it (extraction/jobs.py) so a slow call fails
    # inside the job, where the failure is recorded, rather than being
    # cancelled by the worker.
    extraction_timeout_seconds: float = Field(default=540.0, gt=0)

    # Transcript review (extraction/transcript_review.py). Alongside each
    # extraction, the llm.classifier model lists the transcript passages a
    # professional should confirm: an answer that does not fit its question,
    # unintelligible words, contradictions, impossible values. Best effort: a
    # failed review never fails the extraction. Off, or with no credentials
    # for the llm.classifier role, nothing is attempted.
    transcript_review_enabled: bool = True
    # A warning the model gives with a confidence below this is not reported
    # (it is counted in `suppressed_count`).
    transcript_review_confidence_threshold: float = Field(default=0.7, ge=0.0, le=1.0)
    # Wall-clock limit on the review call; past it the review is stored as
    # failed (transcript_review_timeout) and the extraction goes on.
    transcript_review_timeout_seconds: float = Field(default=120.0, gt=0)

    # Clinical notes (percival.notes; plan 2026-11-22 WP3).
    # PERCIVAL_NOTES_AUTO_ENABLED: generate the default-lens note (SOAP)
    # automatically whenever an extraction version completes. Off = only
    # POST /v1/sessions/{id}/notes generates one.
    notes_auto_enabled: bool = True
    # Wall-clock limit on the note model call, guided retry included (the
    # ARQ job timeout is set above it, as for extraction). The product
    # target is a note within 60 s of the request (specs/note-generation);
    # this is the failure bound, not the target.
    notes_timeout_seconds: float = Field(default=300.0, gt=0)

    # Output templates (percival.templates; specs/output-templates). Wall-clock
    # limit on all mapper calls of one output, guided retry included (the ARQ
    # job timeout is set above it, as for notes). Also bounds a dry-run's
    # model phase.
    templates_timeout_seconds: float = Field(default=300.0, gt=0)

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"

    @property
    def is_production(self) -> bool:
        """PERCIVAL_ENV=prod (docker-compose.prod.yml). Development-only model
        providers (the scripted fakes) refuse to resolve here."""
        return self.env in ("prod", "production")


@lru_cache
def get_settings() -> Settings:
    return Settings()
