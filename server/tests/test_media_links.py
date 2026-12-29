"""Download links for media, served by this server (docs/decisions/0044)."""

import io
import logging
from urllib.parse import urlsplit

import pytest
from botocore.response import StreamingBody
from starlette.testclient import TestClient

from botsapp import media_links, object_storage
from botsapp.app import mcp


@pytest.fixture(autouse=True)
def base_url(monkeypatch):
    monkeypatch.setenv("MCP_BASE_URL", "https://bot.example/")
    media_links._links.clear()


@pytest.fixture(autouse=True)
def bucket(monkeypatch):
    """Object storage as a dict."""
    objects: dict[str, bytes] = {}

    async def upload(data, filename, content_type, ttl):
        key = f"{len(objects)}/{filename}"
        objects[key] = data
        return key

    async def open_object(key):
        if (data := objects.get(key)) is None:
            return None
        return {"Body": StreamingBody(io.BytesIO(data), len(data)), "ContentLength": len(data)}

    monkeypatch.setattr(object_storage, "upload", upload)
    monkeypatch.setattr(object_storage, "open_object", open_object)
    return objects


@pytest.fixture
def client():
    # The real app, so this also covers the route being there and needing no login.
    return TestClient(mcp.http_app(), base_url="https://bot.example")


async def test_link_downloads_the_file_without_a_login(client):
    url = await media_links.publish(b"<script>x</script>", "דוח 1.html", "text/html")
    assert url is not None and url.startswith("https://bot.example/media/")
    r = client.get(urlsplit(url).path)
    assert r.status_code == 200
    assert r.content == b"<script>x</script>"
    # Third-party content on the admin UI's origin: download only, never rendered.
    assert r.headers["content-disposition"].startswith("attachment;")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]


async def test_sender_filename_is_cleaned(client, bucket):
    url = await media_links.publish(b"x", "../../etc/pass\r\nwd", "application/pdf")
    assert url is not None
    assert list(bucket) == ["0/_.._etc_pass__wd"]
    r = client.get(urlsplit(url).path)
    assert r.status_code == 200
    assert "\n" not in r.headers["content-disposition"]


async def test_unknown_expired_and_deleted_links_are_404(client, bucket, monkeypatch):
    assert client.get("/media/nope/a.pdf").status_code == 404
    url = await media_links.publish(b"x", "a.pdf", "application/pdf")
    assert url is not None
    bucket.clear()
    assert client.get(urlsplit(url).path).status_code == 404
    monkeypatch.setattr(media_links, "LINK_TTL_SECONDS", 0)
    url = await media_links.publish(b"x", "a.pdf", "application/pdf")
    assert url is not None
    assert client.get(urlsplit(url).path).status_code == 404


async def test_no_link_without_storage_or_a_public_url(monkeypatch):
    async def no_upload(*args):
        return None

    monkeypatch.setattr(object_storage, "upload", no_upload)
    assert await media_links.publish(b"x", "a.pdf", "application/pdf") is None
    monkeypatch.delenv("MCP_BASE_URL")
    assert await media_links.publish(b"x", "a.pdf", "application/pdf") is None


def test_access_log_hides_the_token():
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/media/secret-token/a.pdf", "1.1", 200),
        None,
    )
    media_links.RedactMediaPaths().filter(record)
    assert "secret-token" not in record.getMessage()
    assert "/media/[redacted]" in record.getMessage()
