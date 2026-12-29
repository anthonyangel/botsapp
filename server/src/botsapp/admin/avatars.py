"""
Profile pictures for the Chats page, kept out of its render path.

Each picture is a separate WAHA call that may go out to WhatsApp, and there is
one per chat. The page renders with whatever is already cached here and asks
for the rest afterwards, a batch at a time.
"""

import asyncio
import logging
import time

from botsapp.bridge import Bridge

logger = logging.getLogger(__name__)

BATCH_LIMIT = 20
_CONCURRENCY = 5
_TIMEOUT_SECONDS = 5.0
# Picture URLs are signed and expire, so don't hold one for long.
_HIT_TTL_SECONDS = 3600.0
# "No picture" and a failed or slow lookup look alike; retry these sooner.
_MISS_TTL_SECONDS = 300.0

# (account id, jid) -> (expiry, url or None)
_cache: dict[tuple[str, str], tuple[float, str | None]] = {}


def clear() -> None:
    _cache.clear()


def _fresh(account: str, jid: str) -> tuple[float, str | None] | None:
    entry = _cache.get((account, jid))
    return entry if entry and entry[0] > time.monotonic() else None


def cached(account: str, jid: str) -> tuple[bool, str | None]:
    """(whether the answer is known, the picture URL if there is one)."""
    entry = _fresh(account, jid)
    return (True, entry[1]) if entry else (False, None)


async def fetch(bridge: Bridge, account: str, jids: list[str]) -> dict[str, str]:
    """Picture URLs for ``jids``; chats without one are left out."""
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def one(jid: str) -> str | None:
        if entry := _fresh(account, jid):
            return entry[1]
        async with gate:
            try:
                url = await asyncio.wait_for(bridge.get_avatar_url(jid), _TIMEOUT_SECONDS)
            except TimeoutError:
                logger.warning("profile picture lookup timed out")
                url = None
        ttl = _HIT_TTL_SECONDS if url else _MISS_TTL_SECONDS
        _cache[(account, jid)] = (time.monotonic() + ttl, url)
        return url

    urls = await asyncio.gather(*(one(j) for j in jids))
    return {jid: url for jid, url in zip(jids, urls, strict=True) if url}
