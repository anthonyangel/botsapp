"""
Unit tests for object_storage.py: the best-effort Tigris store behind
get_media()'s download links for documents and video.

boto3 is a synchronous SDK wrapped in asyncio.to_thread, not aiohttp, so
this mocks the boto3 client directly rather than using aresponses (see
test_waha_client.py's module docstring for why aresponses is otherwise
this project's default for HTTP mocking).
"""

import asyncio
from unittest.mock import ANY, MagicMock, patch

from botsapp.object_storage import open_object, upload

ENV = {
    "BUCKET_NAME": "test-bucket",
    "AWS_ACCESS_KEY_ID": "test-key-id",
    "AWS_SECRET_ACCESS_KEY": "test-secret",
    "AWS_ENDPOINT_URL_S3": "https://fly.storage.tigris.dev",
}


def _clear_tigris_env(monkeypatch):
    for key in (*ENV, "AWS_REGION"):
        monkeypatch.delenv(key, raising=False)


async def test_returns_none_when_not_configured(monkeypatch):
    _clear_tigris_env(monkeypatch)
    result = await upload(b"fake-bytes", "file.pptx", "application/octet-stream", 900)
    assert result is None
    # No boto3 client should even be constructed — nothing to assert on
    # since nothing was mocked in, but a real network call here (there's
    # no mock target) would raise rather than silently succeed.


async def test_uploads_and_returns_the_key(monkeypatch):
    _clear_tigris_env(monkeypatch)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)

    mock_client = MagicMock()
    with patch("boto3.client", return_value=mock_client) as mock_boto3_client:
        result = await upload(b"fake-bytes", "Q4 Slides.pptx", "application/vnd.ms-powerpoint", 900)

    assert result is not None and result.endswith("/Q4 Slides.pptx")
    mock_boto3_client.assert_called_once_with(
        "s3",
        endpoint_url="https://fly.storage.tigris.dev",
        aws_access_key_id="test-key-id",
        aws_secret_access_key="test-secret",
        region_name="auto",
        config=ANY,
    )
    assert mock_boto3_client.call_args.kwargs["config"].s3 == {"addressing_style": "virtual"}
    put_kwargs = mock_client.put_object.call_args.kwargs
    assert put_kwargs["Bucket"] == "test-bucket"
    assert put_kwargs["Body"] == b"fake-bytes"
    assert put_kwargs["ContentType"] == "application/vnd.ms-powerpoint"
    assert put_kwargs["Key"].endswith("/Q4 Slides.pptx")

    # No Tigris address is ever handed out.
    mock_client.generate_presigned_url.assert_not_called()

    # Let the scheduled delete-after-TTL task get created (and immediately
    # cancel it) rather than actually sleeping 15 minutes in a test.
    await asyncio.sleep(0)
    for task in asyncio.all_tasks():
        if task is not asyncio.current_task():
            task.cancel()


async def test_returns_none_and_does_not_raise_when_upload_fails(monkeypatch):
    _clear_tigris_env(monkeypatch)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)

    mock_client = MagicMock()
    mock_client.put_object.side_effect = RuntimeError("network error")
    with patch("boto3.client", return_value=mock_client):
        result = await upload(b"fake-bytes", "file.pptx", "application/octet-stream", 900)

    assert result is None


async def test_uses_custom_region_when_set(monkeypatch):
    _clear_tigris_env(monkeypatch)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AWS_REGION", "us-east-1")

    mock_client = MagicMock()
    with patch("boto3.client", return_value=mock_client) as mock_boto3_client:
        await upload(b"fake-bytes", "file.pptx", "application/octet-stream", 900)

    assert mock_boto3_client.call_args.kwargs["region_name"] == "us-east-1"


async def test_opens_a_stored_object(monkeypatch):
    _clear_tigris_env(monkeypatch)
    assert await open_object("k") is None
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    mock_client = MagicMock()
    with patch("boto3.client", return_value=mock_client):
        assert await open_object("k") is mock_client.get_object.return_value
        mock_client.get_object.side_effect = RuntimeError("gone")
        assert await open_object("k") is None
    mock_client.get_object.assert_called_with(Bucket="test-bucket", Key="k")
