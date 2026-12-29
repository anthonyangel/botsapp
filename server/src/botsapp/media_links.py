"""
Short-lived download links for media, served by this server (docs/decisions/0044).

get_media() hands documents and video back as a link, because some MCP clients
reject an embedded resource whose mimetype they don't know (docs/decisions/0017).
The link is on this server's own host, so a client with restricted network access
only has to allow that one, and the file never leaves the deployment.

A link is bearer access: an unguessable token, valid 15 minutes, held in memory
and backed by a temporary file, so a restart ends every link. The files are
third-party content served from the same origin as the admin UI, so they are
always sent as downloads that a browser may not render or script.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import FileResponse, PlainTextResponse, Response

logger = logging.getLogger(__name__)

LINK_TTL_SECONDS = 15 * 60
ROUTE = "/media/{token}/{filename}"
# Across all live links, so a run of large videos can't fill the disk.
MAX_STORED_BYTES = 500 * 1024 * 1024

_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@dataclass(frozen=True)
class _Link:
    path: Path
    filename: str
    content_type: str
    size: int
    expires_at: float


_links: dict[str, _Link] = {}
_directory: Path | None = None
# asyncio holds only a weak reference to a task, so keep one until it has run.
_pending_deletes: set[asyncio.Task[None]] = set()


def _storage_dir() -> Path:
    global _directory
    if _directory is None:
        _directory = Path(tempfile.mkdtemp(prefix="botsapp-media-"))
    return _directory


def _discard(token: str) -> None:
    if link := _links.pop(token, None):
        link.path.unlink(missing_ok=True)


async def _delete_after_ttl(token: str) -> None:
    await asyncio.sleep(LINK_TTL_SECONDS)
    _discard(token)


async def publish(data: bytes, filename: str, content_type: str) -> str | None:
    """A download URL for ``data``, valid 15 minutes.

    Returns None, never raises, when there is no public URL (``MCP_BASE_URL``),
    no room, or the file can't be written; callers then embed the data instead.
    """
    base_url = os.environ.get("MCP_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        return None
    if sum(link.size for link in _links.values()) + len(data) > MAX_STORED_BYTES:
        logger.warning("No room for a media download link")
        return None

    token = secrets.token_urlsafe(32)
    # The sender chose the filename. It is never used as a path on disk, only as
    # the last part of the URL and the suggested download name.
    name = re.sub(r"[\x00-\x1f/\\]", "_", filename).strip(". ") or "file"
    try:
        path = _storage_dir() / token
        await asyncio.to_thread(path.write_bytes, data)
    except OSError as exc:
        logger.warning("Could not store media for download: %s", exc)
        return None

    _links[token] = _Link(path, name, content_type, len(data), time.monotonic() + LINK_TTL_SECONDS)
    task = asyncio.create_task(_delete_after_ttl(token))
    _pending_deletes.add(task)
    task.add_done_callback(_pending_deletes.discard)
    return f"{base_url}/media/{token}/{quote(name)}"


async def serve(request: Request) -> Response:
    """``GET /media/{token}/{filename}``. No login: the token is the permission."""
    token = request.path_params["token"]
    link = _links.get(token)
    if link is None or time.monotonic() >= link.expires_at:
        _discard(token)
        return PlainTextResponse("Not found or expired", status_code=404, headers=_HEADERS)
    return FileResponse(
        link.path,
        media_type=link.content_type,
        filename=link.filename,
        content_disposition_type="attachment",
        headers=_HEADERS,
    )


class RedactMediaPaths(logging.Filter):
    """Keep download tokens out of uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                "/media/[redacted]" if isinstance(a, str) and a.startswith("/media/") else a
                for a in record.args
            )
        return True
