"""
Where documents and video wait to be downloaded: Fly.io Tigris (S3-compatible),
docs/decisions/0017. Nothing outside this server is given a Tigris address;
media_links.py streams the objects from here (docs/decisions/0044).

WAHA itself can't serve this role — its media endpoint is private-only, always
(see the root CLAUDE.md's architecture table).

Opt-in via BUCKET_NAME/AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY/
AWS_ENDPOINT_URL_S3 (unset by default — see .env.example) — these are exactly
the secret names `fly storage create` sets on the app, so no renaming is needed.
Mirrors transcription.py's contract: get_media() must keep working (falling back
to the embedded blob) whether or not this is configured or succeeds.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid

logger = logging.getLogger(__name__)

# Keeps references to in-flight delete-after-TTL tasks so they aren't
# garbage-collected mid-sleep — asyncio only holds a weak reference to a
# task once nothing else does (see asyncio.create_task's own docs).
_pending_deletes: set[asyncio.Task[None]] = set()


def _client_and_bucket():
    bucket = os.environ.get("BUCKET_NAME", "").strip()
    access_key = os.environ.get("AWS_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY", "").strip()
    endpoint = os.environ.get("AWS_ENDPOINT_URL_S3", "").strip()
    if not (bucket and access_key and secret_key and endpoint):
        return None, None

    import boto3  # local imports: only needed on this opt-in path
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=os.environ.get("AWS_REGION", "auto"),
        # Tigris's recommended style: the bucket is part of the hostname.
        config=Config(s3={"addressing_style": "virtual"}),
    )
    return client, bucket


async def _delete_after(client, bucket: str, key: str, ttl: float) -> None:
    await asyncio.sleep(ttl)
    try:
        await asyncio.to_thread(client.delete_object, Bucket=bucket, Key=key)
    except Exception as exc:
        logger.warning("Failed to delete expired Tigris object %s: %s", key, exc)


async def upload(data: bytes, filename: str, content_type: str, ttl: float) -> str | None:
    """Store ``data`` for ``ttl`` seconds and return its object key.

    Returns None — never raises — if object storage isn't configured, or if the
    upload fails; callers should fall back to embedding the data directly. A
    process restart within ``ttl`` orphans the object (there's no cross-restart
    cleanup here) — a bucket lifecycle rule is worth adding as a backstop for
    that edge case, but isn't set up by this code.
    """
    client, bucket = _client_and_bucket()
    if client is None:
        return None

    key = f"{uuid.uuid4()}/{filename}"
    try:
        await asyncio.to_thread(
            client.put_object,
            Bucket=bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
    except Exception as exc:
        logger.warning("Tigris upload failed, falling back to embedded blob: %s", exc)
        return None

    task = asyncio.create_task(_delete_after(client, bucket, key, ttl))
    _pending_deletes.add(task)
    task.add_done_callback(_pending_deletes.discard)
    return key


async def open_object(key: str):
    """The stored object's ``get_object`` response, or None if it can't be read."""
    client, bucket = _client_and_bucket()
    if client is None:
        return None
    try:
        return await asyncio.to_thread(client.get_object, Bucket=bucket, Key=key)
    except Exception as exc:
        logger.warning("Failed to read Tigris object %s: %s", key, exc)
        return None
