FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

COPY --from=ghcr.io/astral-sh/uv:latest@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /usr/local/bin/uv
# Caddy (docs/decisions/0028): fronts mcp-server and admin-ui on one Fly
# port; see start.sh and Caddyfile. A static binary copied from the official
# image, not installed via apt — no package manager setup, no extra layer.
COPY --from=caddy:2.11.9@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b /usr/bin/caddy /usr/local/bin/caddy

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY pyproject.toml uv.lock* ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src/ src/
COPY start.sh Caddyfile ./
RUN uv sync --frozen --no-dev && chmod +x start.sh

EXPOSE 8000
EXPOSE 8100

# Default is the public MCP server alone; docker-compose overrides `command:`
# for the admin-ui service to run botsapp.admin_main:app on 8100 instead.
# fly.toml overrides this a third way — start.sh, running both in one
# container (see docs/decisions/0013).
CMD ["uv", "run", "uvicorn", "botsapp.main:app", "--host", "0.0.0.0", "--port", "8000"]
