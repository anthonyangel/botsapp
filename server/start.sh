#!/usr/bin/env sh
# Fly-only entrypoint (see docs/decisions/0013, 0028) — runs three processes
# in one container so mcp-server and admin-ui can share one Fly Volume
# (which attaches to only one Machine at a time) while still sitting behind
# one public port. docker-compose.yml doesn't use this: its two containers
# each get their own `command:` and talk directly to the host's 8000/8100.
set -eu

# This entrypoint is the public-facing deploy (Caddy on Fly's public port), so
# the no-login dev escape hatch must never be on here (docs/decisions/0036).
# docker-compose and local runs don't use this script, so they're unaffected.
case "$(printf '%s' "${LOCAL_DEV_DISABLE_AUTH:-}" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes)
    echo "start.sh: refusing to start: LOCAL_DEV_DISABLE_AUTH is set on the public deploy" >&2
    exit 1
    ;;
esac

# --no-sync: the image is already synced at build time. Without it every boot
# reinstalls and recompiles before either backend listens.

# admin-ui: unchanged from pre-0028 — bound to :: (not 0.0.0.0) because it's
# reached two ways on the same Machine: `fly proxy` over the real 6PN IPv6
# interface (confirmed live: 127.0.0.1:8100 refused, ::1:8100 OK, after a
# same-machine IPv6-only regression broke public login), and now also the
# Caddy proxy below, over ::1. Don't "simplify" this to 0.0.0.0.
uv run --no-sync uvicorn botsapp.admin_main:app --host :: --port 8100 &
ADMIN_PID=$!

# mcp-server: no longer Fly's public [http_service] target (that's Caddy,
# below) — it's only ever reached by Caddy, in this same container, so it
# moves to a loopback-only port instead of 0.0.0.0:8000.
#
# The MCP process uses each account's own scoped WAHA key (docs/decisions/0027)
# and must not hold the shared admin key at all, so a bug or a compromise there
# can't reach other sessions or send. Both processes share one environment on
# Fly, so withhold it from this one only; admin-ui, started above, keeps it for
# session lifecycle and key management.
env -u WAHA_API_KEY uv run --no-sync uvicorn botsapp.main:app --host 127.0.0.1 --port 8001 &
MCP_PID=$!

# Before 0028, mcp-server was execed as PID 1, so Fly's health checks and
# restart policy watched it directly: if it died, the whole Machine
# restarted, taking admin-ui with it rather than limping on half-alive.
# Caddy is the main process now and would happily keep answering health checks while
# proxying into a dead backend, so reproduce that guarantee explicitly: if
# either backend exits, bring the container down so Fly restarts it.
#
# `kill -0` alone is not enough: Caddy (exec'd below) never reaps
# the children this script started, so a backend that dies (e.g. OOM-killed)
# becomes a zombie, and `kill -0` still succeeds on a zombie. That left the
# Machine "started" with mcp-server dead and every /mcp request a 502. So
# read the state from /proc and treat zombies (Z) and dead (X) as exited.
#
# Signal $$, not PID 1: on Fly, PID 1 is Fly's own init, not Caddy. $$ is this
# script's PID (also inside the subshell below), which `exec caddy` keeps.
alive() {
  [ -r "/proc/$1/status" ] || return 1
  case "$(sed -n 's/^State:[[:space:]]*\(.\).*/\1/p' "/proc/$1/status" 2>/dev/null)" in
    Z|X|"") return 1 ;;
  esac
  return 0
}
(
  while alive "$ADMIN_PID" && alive "$MCP_PID"; do
    sleep 2
  done
  echo "start.sh: a backend process exited; stopping the container" >&2
  kill -TERM "$$" 2>/dev/null || true
) &

# Caddy: the only thing Fly's public [http_service] (port 8000) ever
# reaches now — bound 0.0.0.0 for the same reason mcp-server used to be
# (Fly's proxy forwards over IPv4 127.0.0.1). Routes /admin/* to admin-ui,
# everything else to mcp-server; see server/Caddyfile.
exec caddy run --config /app/Caddyfile --adapter caddyfile
