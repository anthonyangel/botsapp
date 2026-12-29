"""
Short-lived download links for media, on this server's own host
(docs/decisions/0044).

get_media() hands documents and video back as a link, because some MCP clients
reject an embedded resource whose mimetype they don't know (docs/decisions/0017).
The file is stored in Tigris (object_storage.py) and streamed from there through
this server, so a client with restricted network access only has to allow this
host, not one shared by every Tigris customer.

A link is bearer access: an unguessable token, valid 15 minutes, held in memory,
so a restart ends every link. The files are third-party content served from the
same origin as the admin UI, so they are always sent as downloads that a browser
may not render or script.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from botsapp import object_storage

LINK_TTL_SECONDS = 15 * 60
ROUTE = "/media/{token}/{filename}"
_CHUNK_BYTES = 64 * 1024

_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


@dataclass(frozen=True)
class _Link:
    key: str
    filename: str
    content_type: str
    expires_at: float


_links: dict[str, _Link] = {}


async def publish(data: bytes, filename: str, content_type: str) -> str | None:
    """A download URL for ``data``, valid 15 minutes.

    Returns None, never raises, when there is no public URL (``MCP_BASE_URL``)
    or the file can't be stored; callers then embed the data instead.
    """
    base_url = os.environ.get("MCP_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        return None
    # The sender chose the filename: keep separators and control characters out
    # of the object key, the URL and the download name.
    name = re.sub(r"[\x00-\x1f/\\]", "_", filename).strip(". ") or "file"
    key = await object_storage.upload(data, name, content_type, LINK_TTL_SECONDS)
    if key is None:
        return None

    now = time.monotonic()
    for old in [t for t, link in _links.items() if now >= link.expires_at]:
        del _links[old]
    token = secrets.token_urlsafe(32)
    _links[token] = _Link(key, name, content_type, now + LINK_TTL_SECONDS)
    return f"{base_url}/media/{token}/{quote(name)}"


def _not_found() -> Response:
    return PlainTextResponse("Not found or expired", status_code=404, headers=_HEADERS)


async def serve(request: Request) -> Response:
    """``GET /media/{token}/{filename}``. No login: the token is the permission."""
    link = _links.get(request.path_params["token"])
    if link is None or time.monotonic() >= link.expires_at:
        return _not_found()
    stored = await object_storage.open_object(link.key)
    if stored is None:
        return _not_found()

    body = stored["Body"]

    def chunks():
        try:
            yield from body.iter_chunks(_CHUNK_BYTES)
        finally:
            body.close()

    return StreamingResponse(
        chunks(),
        media_type=link.content_type,
        headers={
            **_HEADERS,
            "Content-Disposition": f"attachment; filename*=utf-8''{quote(link.filename)}",
            "Content-Length": str(stored["ContentLength"]),
        },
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
