"""Log when a client reads one of this server's skills (docs/decisions/0039).

Whether a client loads a skill by itself or only when asked can't be seen from a
good answer, so each skill read is logged: the skill's URI and nothing about the
caller or the request.
"""

from __future__ import annotations

import logging

import mcp_types as mt
from fastmcp.resources.base import ResourceResult
from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext

logger = logging.getLogger(__name__)

SKILL_URI_PREFIX = "skill://"


class SkillReadLogMiddleware(Middleware):
    async def on_read_resource(
        self,
        context: MiddlewareContext[mt.ReadResourceRequestParams],
        call_next: CallNext[mt.ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        uri = str(context.message.uri)
        if uri.startswith(SKILL_URI_PREFIX):
            logger.info("skill read: %s", uri)
        return await call_next(context)
