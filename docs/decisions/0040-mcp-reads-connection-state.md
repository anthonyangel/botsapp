# 0040 — MCP can read the WhatsApp connection state, but not change it

**Status:** Decided (2026-12). Not verified against a live WAHA.

## Context

[0004](0004-chat-allowlist-and-admin-ui.md) put QR pairing and chat allowlisting in the admin UI, not
in MCP. Later the MCP session tools, status included, were removed as redundant with that UI.

The MCP server can be connected while WhatsApp is not. A tool call then failed with "failed due to an
internal error", and two paths looked like real answers: `search_messages` skipped every chat it
couldn't fetch and returned no matches, and `get_media` reported that there was no media.

## Decision

**Pairing and allowlisting stay out of MCP.** The model reads text written by third parties, so an
injected message must not be able to widen what the model sees, and QR or pairing codes (which link
accounts) must not enter model context or transcripts.

0004 also leaned on the admin UI being network-private. That stopped being true with
[0028](0028-caddy-fronted-admin-ui-public-prefix.md). The separation now rests on changes needing a
signed-in person in a browser ([0026](0026-admin-login-authkit-single-org-authn-authz-split.md)).

**Reading the connection state is allowed**, because it grants no access:

- `get_connection_status(account)`, tagged `read`, scoped by `resolve_scope` like every other tool.
  Anyone who can read an account can see its state.
- It returns a fixed state (`connected`, `starting`, `needs_pairing`, `disconnected`, `failed`,
  `unreachable`, `unknown`) and fixed wording, with the admin UI address when a person has to act.
  It returns no QR code, phone number or bridge error text.
- `Bridge.get_connection_state()` is separate from `get_session_status()`, which fetches the QR and
  waits out `STARTING`. It only does one GET, with a 10-second limit.
- The other tools that read from WhatsApp give the same wording when they fail and the connection
  explains it, so a client learns this without having to ask.
- `search_messages` now raises when every fetch fails. A single unreadable chat is still skipped.

## Consequences / not verified

- The mapping from WAHA's statuses, and that a read-only key may read them, rest on 0027 and tests
  against a mocked WAHA.
- A successful but empty answer from WAHA while disconnected would still look empty. The skill tells
  the model to check the state when results look stale or empty.
- A partial failure in `search_messages` is still silent.
