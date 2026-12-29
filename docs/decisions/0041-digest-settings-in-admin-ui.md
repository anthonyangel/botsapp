# 0041 — Digest settings live in the admin UI; the digest runs in the agent

**Status:** Decided (2026-12). Not verified against a live WAHA or a scheduled Claude task.

## Context

The owner wants a daily digest of some WhatsApp groups that is easy to set up and change.

## Decision

- **botsapp holds the settings; the agent does the work.** Scheduling, summarising and delivery stay
  in a scheduled task in the agent. botsapp gets no scheduler, model API key or delivery channel.
- **A Digest page in the admin UI**, per account and per signed-in viewer: tick the groups and write
  instructions. It shows the one-line prompt to schedule, "Run my WhatsApp digest".
- **The group list is the `digest` tag**, so there is one source of truth and `add_tag`/`remove_tag`
  already manage it over MCP. Only groups the viewer is allowed to see are ever included.
- **One read tool, `get_digest_settings`**, returns the instructions and those groups with their
  other tags, so a digest can be arranged by theme. The
  `whatsapp-reading` skill says how to run the digest from it.
- **Instructions can only be changed in the admin UI.** The digest agent follows them on every run,
  so if MCP could write them, one injected message could persist into every later digest. Changing
  the group list over MCP reveals nothing new; at worst a group is dropped, so each digest lists the
  groups it covered.
- **Past digests are not stored.** The agent's task output keeps them.
- `list_messages(since=...)` passes `filter.timestamp.gte` to WAHA and checks the result again. The
  parameter was read from the `noweb-2026.11.1` image's source, not exercised against a paired session.

## Consequences

- New table `digest_settings`, removed with the account, the user or the grant.
- A chat that already had a `digest` tag for another reason is now in the digest.
- The user still creates the scheduled task in the agent once.
