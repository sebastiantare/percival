from functools import lru_cache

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

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"


@lru_cache
def get_settings() -> Settings:
    return Settings()
