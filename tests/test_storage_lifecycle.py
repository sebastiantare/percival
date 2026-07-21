from percival.config import get_settings
from percival.ingestion.storage import (
    chunk_key,
    configure_transient_lifecycle,
    delete_session_audio,
    get_s3_client,
    transient_audio_key,
    upload_audio,
)


async def test_configure_transient_lifecycle_sets_expiration_rule() -> None:
    await configure_transient_lifecycle()

    settings = get_settings()
    client = get_s3_client()
    result = client.get_bucket_lifecycle_configuration(Bucket=settings.s3_bucket_audio)

    rules = result["Rules"]
    assert len(rules) == 1
    rule = rules[0]
    assert rule["Status"] == "Enabled"
    assert rule["Filter"]["Prefix"] == "transient/"
    assert rule["Expiration"]["Days"] == settings.transient_audio_ttl_days


async def test_configure_transient_lifecycle_is_idempotent() -> None:
    await configure_transient_lifecycle()
    await configure_transient_lifecycle()  # must not raise or duplicate rules

    settings = get_settings()
    client = get_s3_client()
    result = client.get_bucket_lifecycle_configuration(Bucket=settings.s3_bucket_audio)
    assert len(result["Rules"]) == 1


async def test_delete_session_audio_removes_batch_upload_object() -> None:
    tenant_id, session_id = "lifecycle-tenant-1", "lifecycle-session-1"
    key = transient_audio_key(tenant_id, session_id, "wav")
    await upload_audio(key, b"fake-wav-bytes", content_type="audio/wav")

    deleted_count = await delete_session_audio(tenant_id, session_id)
    assert deleted_count == 1

    settings = get_settings()
    client = get_s3_client()
    remaining = client.list_objects_v2(
        Bucket=settings.s3_bucket_audio, Prefix=f"transient/{tenant_id}/{session_id}/"
    )
    assert remaining.get("KeyCount", 0) == 0


async def test_delete_session_audio_removes_all_chunks() -> None:
    tenant_id, session_id = "lifecycle-tenant-2", "lifecycle-session-2"
    for seq in range(5):
        key = chunk_key(tenant_id, session_id, seq)
        await upload_audio(key, f"chunk-{seq}".encode(), content_type="audio/pcm16")

    deleted_count = await delete_session_audio(tenant_id, session_id)
    assert deleted_count == 5

    settings = get_settings()
    client = get_s3_client()
    remaining = client.list_objects_v2(
        Bucket=settings.s3_bucket_audio, Prefix=f"transient/{tenant_id}/{session_id}/"
    )
    assert remaining.get("KeyCount", 0) == 0


async def test_delete_session_audio_does_not_touch_other_sessions() -> None:
    tenant_id = "lifecycle-tenant-3"
    key_a = transient_audio_key(tenant_id, "session-a", "wav")
    key_b = transient_audio_key(tenant_id, "session-b", "wav")
    await upload_audio(key_a, b"a", content_type="audio/wav")
    await upload_audio(key_b, b"b", content_type="audio/wav")

    deleted_count = await delete_session_audio(tenant_id, "session-a")
    assert deleted_count == 1

    settings = get_settings()
    client = get_s3_client()
    result = client.head_object(Bucket=settings.s3_bucket_audio, Key=key_b)
    assert result is not None  # session-b's object survives


async def test_delete_session_audio_empty_session_returns_zero() -> None:
    deleted_count = await delete_session_audio("lifecycle-tenant-4", "no-such-session")
    assert deleted_count == 0
