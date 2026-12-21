# 0039 — Publish an Agent Skill over MCP

**Status:** Decided (2026-12). Not yet verified against a live Claude client.

## Context

Anthropic's "skills over MCP" (public beta in Claude and Claude Code, announced 2026-11-24) lets a
server publish skills next to its tools. A client loads one only when it is relevant, and it updates
with the server. The same article lists Tasks and Elicitation as generally available.

Until now the how-to-use-this-server guidance lived in `_INSTRUCTIONS` in `app.py`, which every
client loads on every conversation. It also couldn't hold a multi-step workflow, such as "find the
group, then page through its messages".

FastMCP 4.2 (`fastmcp.skills.provider`) serves skill folders, and the older
`fastmcp.server.providers.skills.SkillProvider` is deprecated in 4.2 and removed in 4.3, so only the
new provider is used here. The `fastmcp>=4.2.10` bump (#107) landed first.

## Decision

- Add one skill, `whatsapp-reading` (`server/src/botsapp/skills/whatsapp-reading/SKILL.md`), served by
  `SkillsDirectoryProvider` registered on the FastMCP instance in `app.py`. It covers the allowlist
  ("empty means nothing visible"), untrusted message content, tags before free-text query, `choose_group`
  for ambiguous names, paging `list_messages`, and `get_media` transcripts being machine-made.
- It's plain files inside the package, so the wheel and the Docker image's `COPY src/` carry it with no
  build step.
- **`_INSTRUCTIONS` stays as it is.** The safety rules (visibility, untrusted content) must hold for
  clients that don't support skills, so they are not moved. The skill repeats them and adds the workflow.
- `tests/test_skills.py` checks the skill is served and that every tool it names exists, so renaming a
  tool can't silently leave the skill stale.

## Not done, and why

- **Elicitation:** already in use. `choose_group` (0024) and the confirm prompts on `leave_group` and
  `delete_message` use it. There is nothing new to add.
- **Tasks:** no tool is slow enough yet to need them. `search_messages` across many chats and
  `get_media` transcription are the candidates if that changes.
- **File uploads:** this server is read-only.

## Consequences / not verified

- Whether claude.ai discovers and loads the skill from a FastMCP server isn't verified here; only the
  in-memory client round trip is tested. Skills also depend on plan and, on Team plans, an admin setting.
- The skill is guidance, not enforcement. The allowlist and the `restrict_tag` block on outbound tools
  remain the actual guarantees.

## Update (2026-12-21): the skill isn't loaded unprompted, so the instructions point to it

First live use in claude.ai: the skill is discovered and loads correctly as
`Botsapp_MCP:whatsapp-reading`, but the model did not load it on its own for a group-reading request.
It only did after being asked, and in the meantime skipped the tag lookup and `choose_group`.

- `_INSTRUCTIONS` now has one line telling the client to read `whatsapp-reading` before using the tools.
  The safety rules stay in the instructions in full; the skill is still not relied on for them.
- `SkillReadLogMiddleware` (`skill_log.py`) logs `skill read: <uri>` at INFO for each read of a
  `skill://` resource, and nothing about the caller, so whether clients load the skill unprompted can
  be checked in the server logs.
- Still unverified: whether the instruction line makes clients load the skill by themselves.
