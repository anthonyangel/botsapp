# 0045 — Tag aliases, per person, applied when searching

**Status:** Decided and implemented (2026-12). Adds to [0007](0007-sqlite-for-metadata-store.md)
and [0025](0025-multi-tenancy-users-accounts-grants.md); supersedes nothing.

## Context

Tags match exactly, apart from case. "What's going on in the BA group" and "... in the Bnei
Akiva group" mean the same thing to the person asking, but only one of them finds the chat unless
every such chat carries both tags, and each new one has to be tagged twice too.

## Decision

- A `tag_aliases` table holds sets of names that mean the same tag. Aliases are symmetric: there
  is no main name. Linking two names that already have aliases merges the sets.
- They are **per person** (email), across all their accounts. Tags are each viewer's own labels
  (0025), so the vocabulary for them is too; an account's owner can't edit someone else's.
- They widen **tag searches only** (`DatabaseManager.search_by_tags_for`). Stored tags are never
  rewritten, so removing an alias undoes it completely, and `add_tag` / `remove_tag` /
  `update_tags` stay literal.
- They never change what is visible: a search still returns only allowed chats.
- `digest` can't be aliased. It selects the digest's groups by that literal tag
  ([0041](0041-digest-settings-in-admin-ui.md)).
- Edited over MCP (`list_tag_aliases`, `add_tag_alias`, `remove_tag_alias`) and on the admin UI's
  Chats page. The tools only touch our own database, so they need no WAHA key action.

## Consequences

- The admin UI's own search box and tag chips still match the literal tag.
- The tag manager app ([0042](0042-tag-manager-mcp-app.md)) shows stored tags, not aliases.
