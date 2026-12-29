# 0042 — A tag manager as an MCP App

**Status:** Decided (2026-12). Not verified in a real MCP client.

## Context

[0041](0041-digest-settings-in-admin-ui.md) left digest group choice to the admin page or to asking in
words. The owner wants to edit it, and tags in general, from inside the chat.

## Decision

- `manage_tags` returns every visible chat and group with its tags, and declares an MCP App
  (`ui://botsapp/tags.html`): filter by name or tag, tick digest groups, add or remove a tag on many
  chats, rename or delete a tag. Clients without MCP Apps get the data only.
- `update_tags` is the one new write, available to the model too. It only touches botsapp's own tags
  and refuses the whole call if any chat isn't visible.
- **Digest instructions are shown but not editable**, and there is no tool to write them (0041).
- The page is one HTML file in the package. It loads the official MCP Apps SDK from unpkg at a pinned
  version, the only outside origin its CSP allows. Chat names and tags are inserted as text only.

## Consequences / not verified

- A compromised SDK file on unpkg could read chat names and change tags from inside the frame. It
  could not send messages, widen the allowlist or change instructions.
- Which Claude clients render the app, and whether they ask before each app-initiated tool call, is
  untested. The page is tested in Chromium against the SDK's own host bridge.
