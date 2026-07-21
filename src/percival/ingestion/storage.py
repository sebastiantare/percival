"""S3-compatible object storage (MinIO locally, same API in production) --
design.md D7: audio handling honors non-retention by architecture.

Object keys are tenant-prefixed (design.md D6): `transient/{tenant_id}/
{session_id}/audio.{ext}`. The `transient/` prefix is what task 2.5's TTL
lifecycle rule targets for the default `discard` retention policy.

boto3's S3 client is synchronous; calls here are wrapped with
anyio.to_thread so they don't block the event loop, since request handlers
that upload audio (potentially tens of MB) shouldn't stall other requests.
"""

from typing import Any, BinaryIO

import anyio
import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError

from percival.config import get_settings

_client: Any = None


def get_s3_client() -> Any:
    global _client
    if _client is None:
        settings = get_settings()
        _client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            config=BotoConfig(signature_version="s3v4"),
            region_name="us-east-1",
        )
    return _client


def transient_audio_key(tenant_id: str, session_id: str, extension: str) -> str:
    ext = extension.lstrip(".")
    return f"transient/{tenant_id}/{session_id}/audio.{ext}"


def chunk_key(tenant_id: str, session_id: str, seq: int) -> str:
    """One S3 object per streamed chunk (not appended into a single growing
    object -- S3/MinIO has no cheap append, and per-chunk objects are
    naturally idempotent: re-uploading the same seq after a reconnect is
    just an overwrite, not a duplicate). A later processing stage
    concatenates them in sequence order."""
    return f"transient/{tenant_id}/{session_id}/chunks/{seq:010d}.bin"


async def ensure_bucket_exists() -> None:
    settings = get_settings()
    client = get_s3_client()

    def _ensure() -> None:
        existing = {b["Name"] for b in client.list_buckets().get("Buckets", [])}
        if settings.s3_bucket_audio not in existing:
            client.create_bucket(Bucket=settings.s3_bucket_audio)

    await anyio.to_thread.run_sync(_ensure)


async def configure_transient_lifecycle() -> None:
    """Backstop TTL on everything under transient/ -- see the
    transient_audio_ttl_days docstring in config.py for why this is a
    backstop, not the primary deletion mechanism. Idempotent: re-applying
    the same rule set is a no-op overwrite, safe to call on every startup."""
    settings = get_settings()
    client = get_s3_client()

    def _configure() -> None:
        client.put_bucket_lifecycle_configuration(
            Bucket=settings.s3_bucket_audio,
            LifecycleConfiguration={
                "Rules": [
                    {
                        "ID": "expire-transient-audio",
                        "Filter": {"Prefix": "transient/"},
                        "Status": "Enabled",
                        "Expiration": {"Days": settings.transient_audio_ttl_days},
                    }
                ]
            },
        )

    await anyio.to_thread.run_sync(_configure)


async def upload_audio(key: str, data: bytes | BinaryIO, *, content_type: str) -> None:
    settings = get_settings()
    client = get_s3_client()
    body = data if isinstance(data, bytes) else data.read()

    def _upload() -> None:
        client.put_object(
            Bucket=settings.s3_bucket_audio, Key=key, Body=body, ContentType=content_type
        )

    await anyio.to_thread.run_sync(_upload)


async def download_audio(key: str) -> bytes:
    settings = get_settings()
    client = get_s3_client()

    def _download() -> bytes:
        obj = client.get_object(Bucket=settings.s3_bucket_audio, Key=key)
        body: bytes = obj["Body"].read()
        return body

    return await anyio.to_thread.run_sync(_download)


async def delete_audio(key: str) -> None:
    settings = get_settings()
    client = get_s3_client()

    def _delete() -> None:
        client.delete_object(Bucket=settings.s3_bucket_audio, Key=key)

    await anyio.to_thread.run_sync(_delete)


def _session_prefix(tenant_id: str, session_id: str) -> str:
    return f"transient/{tenant_id}/{session_id}/"


async def delete_session_audio(tenant_id: str, session_id: str) -> int:
    """Deletes everything under a session's audio prefix -- the batch-upload
    object and/or every streamed chunk, whichever exist. This is the
    explicit `discard` deletion path (specs/compliance-security: audio
    deleted immediately after transcript finalization);
    configure_transient_lifecycle's TTL is the backstop for when this call
    is missed, not a substitute for it. Returns the number of objects
    deleted."""
    settings = get_settings()
    client = get_s3_client()
    prefix = _session_prefix(tenant_id, session_id)

    def _delete_all() -> int:
        deleted = 0
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=settings.s3_bucket_audio, Prefix=prefix):
            objects = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
            if not objects:
                continue
            client.delete_objects(
                Bucket=settings.s3_bucket_audio, Delete={"Objects": objects}
            )
            deleted += len(objects)
        return deleted

    return await anyio.to_thread.run_sync(_delete_all)


async def audio_exists(key: str) -> bool:
    settings = get_settings()
    client = get_s3_client()

    def _head() -> bool:
        try:
            client.head_object(Bucket=settings.s3_bucket_audio, Key=key)
            return True
        except ClientError:
            return False

    return await anyio.to_thread.run_sync(_head)
