"""
Database access layer for chat metadata (tags/allowlist).

This is data whatsapp-mcp owns itself — unlike chat/message history (see
message_store.py), it has nothing bridge-specific about it and doesn't move
if the WhatsApp bridge underneath ever changes.

SQLite-backed (via aiosqlite), not Postgres — this table is small
(family-scale, a few dozen chats at most) and doesn't need a separate
database server.

``chat_access.is_allowed`` is the actual privacy boundary the MCP server
enforces — it's only ever written by ``set_chat_access_allowed``, which the
admin UI calls and nothing in ``tools.py`` does, so a chat can never allow
itself.
"""

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import aiosqlite

from botsapp._queries import metadata_queries as queries

logger = logging.getLogger(__name__)

# Groups carrying this tag are the ones in the daily digest (docs/decisions/0041).
DIGEST_TAG = "digest"
MAX_TAG_NAME = 100


class DatabaseManager:
    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        # An alias edit reads groups then writes them; two at once must not interleave.
        self._alias_lock = asyncio.Lock()

    async def connect(self) -> aiosqlite.Connection:
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        # WAL mode: the MCP server and the admin UI are separate processes
        # that both open this same file — WAL lets the rare writer (a tag
        # edit, an allow-toggle click) proceed without blocking readers.
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.commit()
        logger.info("SQLite metadata store connected: %s", self._db_path)
        return self._conn

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None
            logger.info("SQLite metadata store connection closed")

    @property
    def connection(self) -> aiosqlite.Connection:
        if not self._conn:
            raise RuntimeError("Database not connected — call connect() first.")
        return self._conn

    # ── Schema ─────────────────────────────────────────────────────

    async def ensure_schema(self) -> None:
        """Create the tables if they don't exist yet. Called once at startup."""
        await queries.create_users_table(self.connection)
        await queries.create_accounts_table(self.connection)
        await self._add_missing_account_columns()
        await queries.create_grants_table(self.connection)
        await queries.create_chat_access_table(self.connection)
        await queries.create_tag_aliases_table(self.connection)
        await self._drop_adopted_legacy_tables()
        await self.connection.commit()

    async def _drop_adopted_legacy_tables(self) -> None:
        """Drop the single-tenant ``chat_metadata`` / ``allowed_emails`` tables (0030).

        Their data was adopted into ``chat_access`` / ``users`` by the bootstrap
        (0025), which creates an account. So they are dropped only once an account
        exists, and a database that was never bootstrapped keeps them until it is.
        Starting a build older than this one against the dropped tables would just
        recreate them empty."""
        if not await self.list_accounts():
            return
        await self.connection.execute("DROP TABLE IF EXISTS chat_metadata")
        await self.connection.execute("DROP TABLE IF EXISTS allowed_emails")

    async def _add_missing_account_columns(self) -> None:
        """CREATE TABLE IF NOT EXISTS leaves an older ``accounts`` table as it was;
        add the scoped-key columns to it. Idempotent."""
        cursor = await self.connection.execute("PRAGMA table_info(accounts)")
        have = {row[1] async for row in cursor}
        for column in ("waha_key_id", "waha_key_ciphertext", "waha_key_actions"):
            if column not in have:
                await self._add_text_column("accounts", column)

    async def _add_text_column(self, table: str, column: str) -> None:
        """``ALTER TABLE .. ADD COLUMN``, tolerating another process having just added
        it. The MCP server and the admin UI both run this at startup against the same
        file, and the check above and the ALTER are not atomic: on the first start
        after an upgrade the loser would otherwise crash (the admin UI, being
        backgrounded on Fly, would then stay down)."""
        try:
            await self.connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
        except aiosqlite.OperationalError as exc:
            if "duplicate column name" not in str(exc):
                raise

    @staticmethod
    def _account_row(row: aiosqlite.Row) -> dict[str, Any]:
        d = dict(row)
        raw = d.get("waha_key_actions")
        d["waha_key_actions"] = json.loads(raw) if raw else None
        return d

    @staticmethod
    def _row_to_dict(row: aiosqlite.Row) -> dict[str, Any]:
        """SQLite has no array or boolean type — tags round-trips through
        JSON text, is_allowed through 0/1 — so every read goes through here
        to hand callers tags: list[str] and is_allowed: bool."""
        d = dict(row)
        d["tags"] = json.loads(d["tags"]) if d.get("tags") else []
        d["is_allowed"] = bool(d.get("is_allowed"))
        return d

    # ── Users ────────────────────────────────────────────────────────────
    # The "botsapp user" (docs/decisions/0025): an email that may log in.

    @staticmethod
    def _normalize_email(email: str) -> str:
        return email.strip().lower()

    async def is_email_allowed(self, email: str) -> bool:
        """Whether this email may authenticate to the MCP server at all
        (app.py's allowed_family_email, docs/decisions/0015)."""
        return await self.get_user(email) is not None

    @staticmethod
    def _user_row(row: aiosqlite.Row) -> dict[str, Any]:
        d = dict(row)
        d["is_admin"] = bool(d["is_admin"])
        return d

    async def add_user(self, email: str, display_name: str = "", is_admin: bool = False) -> None:
        await queries.add_user(
            self.connection,
            email=self._normalize_email(email),
            display_name=display_name,
            is_admin=is_admin,
        )
        await self.connection.commit()

    async def get_user(self, email: str) -> dict[str, Any] | None:
        row = await queries.get_user(self.connection, email=self._normalize_email(email))
        return self._user_row(row) if row else None

    async def list_users(self) -> list[dict[str, Any]]:
        return [self._user_row(r) async for r in queries.list_users(self.connection)]

    async def set_user_admin(self, email: str, is_admin: bool) -> None:
        await queries.set_user_admin(
            self.connection, email=self._normalize_email(email), is_admin=is_admin
        )
        await self.connection.commit()

    async def set_user_display_name(self, email: str, display_name: str) -> None:
        await queries.set_user_display_name(
            self.connection, email=self._normalize_email(email), display_name=display_name
        )
        await self.connection.commit()

    async def owned_account_count(self, email: str) -> int:
        row = await queries.count_accounts_owned_by(
            self.connection, email=self._normalize_email(email)
        )
        return int(row["n"]) if row else 0

    async def remove_user(self, email: str) -> None:
        """Delete a user, their grants and what they'd been shown. Refuses if
        they still own an account — transfer or delete that first, so a paired
        WhatsApp number is never orphaned."""
        email = self._normalize_email(email)
        owned = await queries.count_accounts_owned_by(self.connection, email=email)
        if owned and owned["n"]:
            raise ValueError(f"{email} still owns {owned['n']} account(s)")
        await queries.delete_user_grants(self.connection, email=email)
        await queries.delete_user_chat_access(self.connection, email=email)
        await queries.delete_user_tag_aliases(self.connection, email=email)
        await queries.delete_user(self.connection, email=email)
        await self.connection.commit()

    # ── Accounts & grants ────────────────────────────────────────────────

    async def add_account(
        self, account_id: str, owner_email: str, waha_session: str, label: str = ""
    ) -> None:
        owner = self._normalize_email(owner_email)
        if await self.get_user(owner) is None:
            raise ValueError(f"unknown user {owner}")
        await queries.add_account(
            self.connection,
            id=account_id,
            owner_email=owner,
            label=label,
            waha_session=waha_session,
        )
        await self.connection.commit()

    # ── Scoped WAHA key (docs/decisions/0027) ────────────────────────────

    async def get_account_key(self, account_id: str) -> dict[str, Any] | None:
        """``{key_id, ciphertext, actions}`` for the account, or None if it has no
        key. The only read that returns the ciphertext."""
        row = await queries.get_account_key(self.connection, account_id=account_id)
        if row is None or not row["waha_key_ciphertext"]:
            return None
        return {
            "key_id": row["waha_key_id"],
            "ciphertext": row["waha_key_ciphertext"],
            "actions": json.loads(row["waha_key_actions"]) if row["waha_key_actions"] else {},
        }

    async def set_account_key(
        self, account_id: str, key_id: str, ciphertext: str, actions: dict[str, bool]
    ) -> None:
        await queries.set_account_key(
            self.connection,
            account_id=account_id,
            key_id=key_id,
            ciphertext=ciphertext,
            actions=json.dumps(actions),
        )
        await self.connection.commit()

    async def set_account_key_actions(self, account_id: str, actions: dict[str, bool]) -> None:
        await queries.set_account_key_actions(
            self.connection, account_id=account_id, actions=json.dumps(actions)
        )
        await self.connection.commit()

    async def clear_account_key(self, account_id: str) -> None:
        await queries.clear_account_key(self.connection, account_id=account_id)
        await self.connection.commit()

    async def delete_account(self, account_id: str) -> None:
        """Remove an account with its grants and every viewer's chat access.
        The caller deletes the WAHA session first (see BridgeRegistry)."""
        await queries.delete_account_grants(self.connection, account_id=account_id)
        await queries.delete_account_chat_access(self.connection, account_id=account_id)
        await queries.delete_account(self.connection, account_id=account_id)
        await self.connection.commit()

    async def get_account(self, account_id: str) -> dict[str, Any] | None:
        row = await queries.get_account(self.connection, id=account_id)
        return self._account_row(row) if row else None

    async def list_accounts(self) -> list[dict[str, Any]]:
        return [self._account_row(r) async for r in queries.list_accounts(self.connection)]

    async def list_accounts_for_user(self, email: str) -> list[dict[str, Any]]:
        email = self._normalize_email(email)
        return [
            self._account_row(r)
            async for r in queries.list_accounts_for_user(self.connection, email=email)
        ]

    async def has_account_access(self, account_id: str, email: str) -> bool:
        row = await queries.has_account_access(
            self.connection, account_id=account_id, email=self._normalize_email(email)
        )
        return row is not None

    async def grant_account(self, account_id: str, user_email: str) -> None:
        user = self._normalize_email(user_email)
        if await self.get_user(user) is None or await self.get_account(account_id) is None:
            raise ValueError("unknown user or account")
        await queries.add_grant(self.connection, account_id=account_id, user_email=user)
        await self.connection.commit()

    async def revoke_account(self, account_id: str, user_email: str) -> None:
        """Remove a grant and everything that viewer had been shown.

        A no-op for the account's owner: the owner holds access implicitly
        (see ``has_account_access``), never via a grant, so there is nothing
        to revoke — and running the delete anyway would wipe the owner's own
        chat_access rows (their allowlist/tags), since those are keyed by
        viewer_email like any other viewer's.
        """
        user = self._normalize_email(user_email)
        account = await self.get_account(account_id)
        if account is not None and account["owner_email"] == user:
            return
        await queries.remove_grant(self.connection, account_id=account_id, user_email=user)
        await queries.remove_viewer_chat_access(
            self.connection, account_id=account_id, user_email=user
        )
        await self.connection.commit()

    async def list_grants(self, account_id: str) -> list[str]:
        return [
            r["user_email"]
            async for r in queries.list_grants(self.connection, account_id=account_id)
        ]

    # ── Per-(account, viewer) chat access ────────────────────────────────
    # Every method
    # requires the viewer to actually hold access to the account, so a
    # revoked or never-granted viewer can neither read nor write rows.

    async def _require_access(self, account_id: str, viewer_email: str) -> str:
        viewer = self._normalize_email(viewer_email)
        if not await self.has_account_access(account_id, viewer):
            raise PermissionError(f"{viewer} has no access to account {account_id}")
        return viewer

    async def set_chat_access_allowed(
        self, account_id: str, viewer_email: str, jid: str, is_allowed: bool, *, acting_email: str
    ) -> None:
        """Change what ``viewer_email`` is allowed to see on this account.

        Only the account's owner may call this — otherwise a viewer the
        account was shared with could simply allow every chat for themself,
        which the MCP server would then honour. Enforced here, not just by
        the admin UI's route handler, so no other caller can bypass it.
        """
        viewer = await self._require_access(account_id, viewer_email)
        account = await self.get_account(account_id)
        actor = self._normalize_email(acting_email)
        if account is None or account["owner_email"] != actor:
            raise PermissionError(f"{actor} is not the owner of account {account_id}")
        await queries.set_chat_access_allowed(
            self.connection,
            account_id=account_id,
            viewer_email=viewer,
            jid=jid,
            is_allowed=is_allowed,
        )
        await self.connection.commit()

    async def upsert_chat_access_tags(
        self, account_id: str, viewer_email: str, jid: str, tags: list[str]
    ) -> None:
        viewer = await self._require_access(account_id, viewer_email)
        await queries.upsert_chat_access_tags(
            self.connection,
            account_id=account_id,
            viewer_email=viewer,
            jid=jid,
            tags=json.dumps(tags),
        )
        await self.connection.commit()

    async def get_chat_access(
        self, account_id: str, viewer_email: str, jid: str
    ) -> dict[str, Any] | None:
        viewer = self._normalize_email(viewer_email)
        if not await self.has_account_access(account_id, viewer):
            return None
        row = await queries.get_chat_access(
            self.connection, account_id=account_id, viewer_email=viewer, jid=jid
        )
        return self._row_to_dict(row) if row else None

    async def list_allowed_jids_for(self, account_id: str, viewer_email: str) -> set[str]:
        """Empty for a viewer without access to the account, even if stale
        chat_access rows exist — the grant is checked on every read."""
        viewer = self._normalize_email(viewer_email)
        if not await self.has_account_access(account_id, viewer):
            return set()
        return {
            r["jid"]
            async for r in queries.list_allowed_jids_for_viewer(
                self.connection, account_id=account_id, viewer_email=viewer
            )
        }

    async def search_by_tags_for(
        self, account_id: str, viewer_email: str, tags: list[str]
    ) -> list[dict[str, Any]]:
        """Allowed chats carrying any of ``tags`` (case-insensitive: tags are typed by
        a person or guessed from a phrasing, so "Shaked" vs "shaked" mustn't miss).
        A full scan in Python, free at this table's family scale. ``name`` falls back
        to the jid; this table has no contacts data to resolve one from."""
        viewer = self._normalize_email(viewer_email)
        if not await self.has_account_access(account_id, viewer):
            return []
        wanted = await self._with_aliases(viewer, {t.casefold() for t in tags})
        rows = [
            self._row_to_dict(r)
            async for r in queries.list_chat_access_rows(
                self.connection, account_id=account_id, viewer_email=viewer
            )
        ]
        matches = [r for r in rows if wanted & {t.casefold() for t in r["tags"]}]
        for r in matches:
            r["name"] = r["jid"]
        matches.sort(key=lambda r: r["updated_at"], reverse=True)
        return matches

    # ── Tag aliases (docs/decisions/0045) ────────────────────────────────
    # Per person, across their accounts. They widen tag searches only; the tags
    # stored on chats are never rewritten.

    async def _alias_rows(self, viewer: str) -> list[dict[str, Any]]:
        return [
            dict(r) async for r in queries.list_tag_alias_rows(self.connection, viewer_email=viewer)
        ]

    async def _with_aliases(self, viewer: str, keys: set[str]) -> set[str]:
        """``keys`` (casefolded tags) plus every alias of any of them."""
        rows = await self._alias_rows(viewer)
        groups = {r["group_id"] for r in rows if r["name_key"] in keys}
        return keys | {r["name_key"] for r in rows if r["group_id"] in groups}

    async def list_tag_aliases(self, viewer_email: str) -> list[list[str]]:
        """Each entry is a set of names that mean the same tag, sorted."""
        groups: dict[str, list[str]] = {}
        for r in await self._alias_rows(self._normalize_email(viewer_email)):
            groups.setdefault(r["group_id"], []).append(r["name"])
        return list(groups.values())

    async def add_tag_alias(self, viewer_email: str, tag: str, alias: str) -> None:
        """Make ``tag`` and ``alias`` mean the same. If either already has
        aliases, the two sets are merged. Raises ValueError for unusable names."""
        viewer = self._normalize_email(viewer_email)
        names = [tag.strip(), alias.strip()]
        for name in names:
            if not name or len(name) > MAX_TAG_NAME or "," in name:
                raise ValueError(f"A tag name needs 1-{MAX_TAG_NAME} characters and no commas.")
            if name.casefold() == DIGEST_TAG:
                raise ValueError(
                    f"\"{DIGEST_TAG}\" picks the digest's groups and can't be aliased."
                )
        keys = [n.casefold() for n in names]
        if keys[0] == keys[1]:
            raise ValueError("Those are already the same tag (case doesn't matter).")
        async with self._alias_lock:
            known = {r["name_key"]: r["group_id"] for r in await self._alias_rows(viewer)}
            found = [known[k] for k in keys if k in known]
            group_id = found[0] if found else uuid.uuid4().hex
            for other in set(found) - {group_id}:
                await queries.merge_tag_alias_groups(
                    self.connection, viewer_email=viewer, from_id=other, into_id=group_id
                )
            for key, name in zip(keys, names, strict=True):
                await queries.add_tag_alias_name(
                    self.connection,
                    viewer_email=viewer,
                    name_key=key,
                    name=name,
                    group_id=group_id,
                )
            await self.connection.commit()

    async def remove_tag_alias(self, viewer_email: str, name: str) -> None:
        """Drop ``name`` from its set of aliases. A no-op if it has none."""
        viewer = self._normalize_email(viewer_email)
        async with self._alias_lock:
            await queries.delete_tag_alias_name(
                self.connection, viewer_email=viewer, name_key=name.strip().casefold()
            )
            await queries.delete_lone_tag_aliases(self.connection, viewer_email=viewer)
            await self.connection.commit()

    # ── Bootstrap ────────────────────────────────────────────────────────

    async def bootstrap(
        self, admin_email: str, waha_session: str, account_id: str = "default"
    ) -> None:
        """Idempotently make ``admin_email`` an admin user with the bootstrap account
        bound to the existing WAHA session (0025). Safe to run from both processes
        at every start; never overwrites rows that already exist."""
        admin = self._normalize_email(admin_email)
        await self.add_user(admin, is_admin=True)
        await self.set_user_admin(admin, True)
        await self.add_account(account_id, admin, waha_session, label="Primary")
        await self.connection.commit()
