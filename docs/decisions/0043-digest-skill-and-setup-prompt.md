# 0043 — A digest skill and a setup prompt

**Status:** Decided (2026-12). Not verified in a real MCP client.

## Context

The digest needs a one-time setup: a scheduled task in the agent with the user's preferences. An MCP
server can't create one, since it only answers calls and can't reach the client's scheduler. Claude
often can, and needs to be told how.

## Decision

- A second skill, `whatsapp-digest`, holds how to **set up** and how to **run** a digest, including
  grouping by tags. It has its own description, so "set up my digest" or "what did I miss" can load
  it. `whatsapp-reading` points to it.
- Setup asks for time and preferences, writes the task prompt from a template, and creates the task
  with the client's own scheduling tool when there is one. Otherwise the user pastes the prompt.
- An MCP prompt, `set_up_digest`, returns the skill's text, so clients that list prompts offer it in
  their menu and clients without skills get the same steps. The skill stays the only copy.
- 0041's split holds: the user's preferences live in the task prompt, not the skill or botsapp.

## Consequences / not verified

- Whether a given Claude client can create scheduled tasks from a chat, lists MCP prompts, or loads
  the skill unprompted (see 0039's update) is untested.
- "Only the WhatsApp connector" for the task is guidance to the model, not something botsapp can
  enforce.
