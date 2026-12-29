"""
Unit tests for MCP tool functions.

Tools import botsapp.state, which conftest.py replaces with mocks,
so these tests never touch a real database, HTTP endpoint, or concrete
bridge (mock_bridge is spec'd against bridge.Bridge, the Protocol
WAHAClient implements).
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Audio, File, Image
from mcp.types import ElicitRequestFormParams, InputRequiredResult, ResourceLink

import botsapp.state as state
from botsapp.bridge import GroupInfo, LabelInfo, SendResult
from botsapp.db import DatabaseManager
from botsapp.message_store import ChatNotAllowedError
from botsapp.tools import (
    MAX_GROUP_CHOICES,
    MAX_LIST_LIMIT,
    TRANSCRIPT_LABEL,
    GroupChoice,
    add_tag,
    add_tag_alias,
    choose_group,
    clear_tags,
    create_group,
    delete_message,
    disconnect_whatsapp,
    edit_message,
    get_admin_url,
    get_chat_metadata,
    get_connection_status,
    get_digest_settings,
    get_group_info,
    get_media,
    leave_group,
    list_chats,
    list_communities,
    list_groups,
    list_labels,
    list_messages,
    list_newsletters,
    list_tag_aliases,
    manage_tags,
    mark_read,
    remove_tag,
    remove_tag_alias,
    search_messages,
    send_contact,
    send_location,
    send_media,
    send_message,
    send_poll,
    send_reaction,
    set_chat_presence,
    set_group_name,
    set_group_topic,
    update_group_participants,
    update_tags,
)


def _dump(result):
    """Plain-dict view of a tool's pydantic result (aliases as serialized)."""
    if isinstance(result, list):
        return [_dump(r) for r in result]
    return result.model_dump(by_alias=True)


# ── Read tools ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def no_media_links(monkeypatch):
    """get_media embeds the file unless a test says a link can be made."""
    monkeypatch.setattr("botsapp.tools.media_links.publish", AsyncMock(return_value=None))


async def test_list_chats_delegates_to_message_store(mock_message_store: AsyncMock):
    mock_message_store.get_chats.return_value = [{"jid": "1@g.us", "name": "Alice"}]
    result = _dump(await list_chats(limit=10))
    mock_message_store.get_chats.assert_awaited_once_with(limit=11, offset=0)
    assert result == {
        "items": [
            {"jid": "1@g.us", "name": "Alice", "last_message": None, "last_message_at": None}
        ],
        "next_offset": None,
    }


async def test_list_chats_reports_next_offset_when_more_results_exist(
    mock_message_store: AsyncMock,
):
    # The tool fetches limit+1 rows; the extra one only signals "more exist".
    mock_message_store.get_chats.return_value = [
        {"jid": f"{i}@g.us", "name": str(i)} for i in range(3)
    ]
    result = _dump(await list_chats(limit=2, offset=4))
    assert [c["jid"] for c in result["items"]] == ["0@g.us", "1@g.us"]
    assert result["next_offset"] == 6


async def test_list_chats_default_limit(mock_message_store: AsyncMock):
    mock_message_store.get_chats.return_value = []
    await list_chats()
    mock_message_store.get_chats.assert_awaited_once_with(limit=51, offset=0)


async def test_list_chats_clamps_excessive_limit(mock_message_store: AsyncMock):
    # A caller (or a confused MCP client) passing an enormous limit must
    # not be able to force an unbounded-size response — same failure mode
    # as the list_groups field leak, via a different lever (row count
    # instead of row size). See MAX_LIST_LIMIT in tools.py.
    mock_message_store.get_chats.return_value = []
    await list_chats(limit=1_000_000)
    mock_message_store.get_chats.assert_awaited_once_with(limit=201, offset=0)


async def test_list_chats_raises_tool_error_without_leaking_internals(
    mock_message_store: AsyncMock,
):
    mock_message_store.get_chats.side_effect = RuntimeError("pool closed")
    with pytest.raises(ToolError) as exc_info:
        await list_chats()
    assert "pool closed" not in str(exc_info.value)


async def test_list_chats_by_query_uses_search_chats(mock_message_store: AsyncMock):
    mock_message_store.search_chats.return_value = [{"jid": "a@g.us", "name": "Alice"}]
    result = _dump(await list_chats(query="Alice"))
    mock_message_store.search_chats.assert_awaited_once_with(query="Alice", limit=51, offset=0)
    assert [c["jid"] for c in result["items"]] == ["a@g.us"]
    assert result["next_offset"] is None


async def test_list_chats_by_tags_uses_db_search_by_tags(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    # search_by_tags only locates matching jids — the full chat record
    # (matching every other branch's documented shape: jid, name,
    # last_message, last_message_at) comes from
    # message_store.get_chats (bulk: WAHA has no single-chat endpoint).
    mock_db.search_by_tags.return_value = [{"jid": "a@g.us", "tags": ["vip"]}]
    mock_message_store.get_chats.return_value = [
        {
            "jid": "a@g.us",
            "name": "Alice",
            "last_message": "hi",
            "last_message_at": "2026-01-01T00:00:00Z",
        }
    ]
    result = _dump(await list_chats(tags=["vip"]))
    mock_db.search_by_tags.assert_awaited_once_with(tags=["vip"])
    mock_message_store.get_chats.assert_awaited_once()
    assert result == {
        "items": [
            {
                "jid": "a@g.us",
                "name": "Alice",
                "last_message": "hi",
                "last_message_at": "2026-01-01T00:00:00Z",
            }
        ],
        "next_offset": None,
    }


async def test_list_chats_by_tags_paginates_after_dropping_unresolved_matches(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    # The first match has no chat record; offset must count resolved chats,
    # not raw tag matches, or this page would come back short/empty.
    mock_db.search_by_tags.return_value = [
        {"jid": "gone@g.us"},
        {"jid": "a@g.us"},
        {"jid": "b@g.us"},
    ]
    chats = {
        "a@g.us": {"jid": "a@g.us", "name": "A"},
        "b@g.us": {"jid": "b@g.us", "name": "B"},
    }
    mock_message_store.get_chats.return_value = list(chats.values())
    result = _dump(await list_chats(tags=["vip"], limit=1))
    assert [c["jid"] for c in result["items"]] == ["a@g.us"]
    assert result["next_offset"] == 1


async def test_list_chats_by_tags_skips_matches_with_no_chat_record(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    mock_db.search_by_tags.return_value = [{"jid": "a@g.us", "tags": ["vip"]}]
    mock_message_store.get_chats.return_value = []
    result = _dump(await list_chats(tags=["vip"]))
    assert result == {"items": [], "next_offset": None}


async def test_list_messages_passes_all_params(mock_message_store: AsyncMock):
    mock_message_store.list_messages.return_value = []
    await list_messages(jid="972123@s.whatsapp.net", limit=20, offset=40)
    mock_message_store.list_messages.assert_awaited_once_with(
        jid="972123@s.whatsapp.net", limit=21, offset=40, since=None
    )


async def test_list_messages_defaults(mock_message_store: AsyncMock):
    mock_message_store.list_messages.return_value = []
    await list_messages(jid="972123@s.whatsapp.net")
    mock_message_store.list_messages.assert_awaited_once_with(
        jid="972123@s.whatsapp.net", limit=51, offset=0, since=None
    )


async def test_list_messages_clamps_excessive_limit(mock_message_store: AsyncMock):
    mock_message_store.list_messages.return_value = []
    await list_messages(jid="972123@s.whatsapp.net", limit=1_000_000)
    mock_message_store.list_messages.assert_awaited_once_with(
        jid="972123@s.whatsapp.net", limit=201, offset=0, since=None
    )


async def test_list_messages_not_allowed_returns_error(mock_message_store: AsyncMock):
    mock_message_store.list_messages.side_effect = ChatNotAllowedError(
        "chat 'x@g.us' is not in the allowlist"
    )
    with pytest.raises(ToolError, match="not in the allowlist"):
        await list_messages(jid="x@g.us")


# ── Write tools ───────────────────────────────────────────────────────────────


async def test_send_message_delegates_to_bridge(mock_bridge: AsyncMock):
    mock_bridge.send_message.return_value = SendResult(success=True, message_id="abc")
    result = await send_message(to="15551234567", text="Hello")
    mock_bridge.send_message.assert_awaited_once_with(to="15551234567", text="Hello")
    assert result["success"] is True
    assert result["message_id"] == "abc"


async def test_send_message_error(mock_bridge: AsyncMock):
    mock_bridge.send_message.side_effect = RuntimeError("network error")
    result = await send_message(to="123", text="hi")
    assert "error" in result


async def test_send_media_delegates(mock_bridge: AsyncMock):
    mock_bridge.send_media.return_value = SendResult(success=True)
    result = await send_media(
        to="15551234567", media_url="http://img.example/a.jpg", media_type="image", caption="hi"
    )
    mock_bridge.send_media.assert_awaited_once_with(
        to="15551234567", media_url="http://img.example/a.jpg", media_type="image", caption="hi"
    )
    assert result["success"] is True


# ── Group tools ───────────────────────────────────────────────────────────────


def _group(
    jid: str = "g1@g.us",
    name: str = "Test",
    topic: str = "",
    participant_count: int = 2,
    participants: list[str] | None = None,
    is_community: bool = False,
    linked_parent_jid: str = "",
    invite_link: str | None = None,
) -> GroupInfo:
    return GroupInfo(
        jid=jid,
        name=name,
        topic=topic,
        participant_count=participant_count,
        participants=participants or [],
        is_community=is_community,
        linked_parent_jid=linked_parent_jid,
        invite_link=invite_link,
    )


async def test_list_groups_delegates_to_bridge(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [_group()]
    result = _dump(await list_groups())["items"]
    mock_bridge.list_groups.assert_awaited_once()
    assert result[0]["jid"] == "g1@g.us"
    assert result[0]["name"] == "Test"
    assert result[0]["participant_count"] == 2
    assert result[0]["is_community"] is False


async def test_list_groups_excludes_chats_not_in_allowlist(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    mock_db.list_allowed_jids.return_value = {"g1@g.us"}
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Allowed"),
        _group(jid="g2@g.us", name="Not allowed"),
    ]
    result = _dump(await list_groups())["items"]
    assert [g["jid"] for g in result] == ["g1@g.us"]


async def test_list_groups_excludes_communities_by_default(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Community", is_community=True),
        _group(jid="g2@g.us", name="Regular", is_community=False),
    ]
    result = _dump(await list_groups())["items"]
    assert len(result) == 1
    assert result[0]["name"] == "Regular"


async def test_list_groups_include_communities(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Community", is_community=True),
        _group(jid="g2@g.us", name="Regular", is_community=False),
    ]
    result = _dump(await list_groups(exclude_communities=False))["items"]
    assert len(result) == 2
    assert result[0]["is_community"] is True


async def test_list_groups_paginates_with_next_offset(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid=f"g{i}@g.us", name=f"G{i}") for i in range(5)
    ]
    first = _dump(await list_groups(limit=2))
    assert [g["jid"] for g in first["items"]] == ["g0@g.us", "g1@g.us"]
    assert first["next_offset"] == 2
    last = _dump(await list_groups(limit=2, offset=4))
    assert [g["jid"] for g in last["items"]] == ["g4@g.us"]
    assert last["next_offset"] is None


async def test_list_groups_limit_is_capped(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid=f"g{i}@g.us", name=f"G{i}") for i in range(MAX_LIST_LIMIT + 5)
    ]
    page = _dump(await list_groups(limit=10_000))
    assert len(page["items"]) == MAX_LIST_LIMIT
    assert page["next_offset"] == MAX_LIST_LIMIT


async def test_list_communities_paginates_with_next_offset(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid=f"c{i}@g.us", name=f"C{i}", is_community=True) for i in range(3)
    ]
    page = _dump(await list_communities(limit=2))
    assert [c["jid"] for c in page["items"]] == ["c0@g.us", "c1@g.us"]
    assert page["next_offset"] == 2


async def test_list_groups_error(mock_bridge: AsyncMock):
    mock_bridge.list_groups.side_effect = RuntimeError("timeout")
    with pytest.raises(ToolError):
        await list_groups()


# ── Labels ───────────────────────────────────────────────────────────────────


def _labels(mock_bridge: AsyncMock, by_label: dict[str, list[str]]) -> None:
    mock_bridge.list_labels.return_value = [
        LabelInfo(id=lid, name=name) for lid, name in [("8", "Estate Agents"), ("9", "Ari")]
    ]
    mock_bridge.get_label_chat_jids.side_effect = lambda lid: by_label.get(lid, [])


async def test_list_labels_counts_only_visible_chats(mock_bridge: AsyncMock, mock_db: AsyncMock):
    _labels(mock_bridge, {"8": ["a@g.us", "hidden@g.us"], "9": ["hidden@g.us"]})
    mock_db.list_allowed_jids.return_value = {"a@g.us"}
    # "Ari" holds only a hidden chat, so its name must not be revealed at all.
    assert _dump(await list_labels()) == [{"id": "8", "name": "Estate Agents", "chat_count": 1}]


async def test_list_labels_error_hides_internals(mock_bridge: AsyncMock):
    mock_bridge.list_labels.side_effect = RuntimeError("waha 500")
    with pytest.raises(ToolError) as exc_info:
        await list_labels()
    assert "waha 500" not in str(exc_info.value)


async def test_list_chats_by_label_name_is_case_insensitive_and_allowlisted(
    mock_bridge: AsyncMock, mock_db: AsyncMock, mock_message_store: AsyncMock
):
    _labels(mock_bridge, {"8": ["a@g.us", "hidden@g.us", "b@g.us"]})
    mock_db.list_allowed_jids.return_value = {"a@g.us", "b@g.us"}
    mock_message_store.get_chats.return_value = [
        {"jid": j, "name": j} for j in ("a@g.us", "b@g.us", "c@g.us")
    ]
    result = _dump(await list_chats(labels=["estate AGENTS"]))
    assert [c["jid"] for c in result["items"]] == ["a@g.us", "b@g.us"]


async def test_list_chats_by_label_id_unions_labels_without_duplicates(
    mock_bridge: AsyncMock, mock_message_store: AsyncMock
):
    _labels(mock_bridge, {"8": ["a@g.us", "b@g.us"], "9": ["b@g.us", "c@g.us"]})
    mock_message_store.get_chats.return_value = [
        {"jid": j, "name": j} for j in ("a@g.us", "b@g.us", "c@g.us")
    ]
    result = _dump(await list_chats(labels=["8", "Ari"]))
    assert [c["jid"] for c in result["items"]] == ["a@g.us", "b@g.us", "c@g.us"]


async def test_list_chats_unknown_label_returns_empty(
    mock_bridge: AsyncMock, mock_message_store: AsyncMock
):
    _labels(mock_bridge, {"8": ["a@g.us"]})
    result = _dump(await list_chats(labels=["Nope"]))
    assert result == {"items": [], "next_offset": None}


async def test_list_chats_labels_and_tags_intersect(
    mock_bridge: AsyncMock, mock_db: AsyncMock, mock_message_store: AsyncMock
):
    _labels(mock_bridge, {"8": ["a@g.us", "b@g.us"]})
    mock_db.search_by_tags.return_value = [{"jid": "b@g.us", "tags": ["vip"]}]
    mock_message_store.get_chats.return_value = [
        {"jid": j, "name": j} for j in ("a@g.us", "b@g.us", "c@g.us")
    ]
    result = _dump(await list_chats(labels=["Estate Agents"], tags=["vip"]))
    assert [c["jid"] for c in result["items"]] == ["b@g.us"]


async def test_list_groups_filters_by_tags(mock_bridge: AsyncMock, mock_db: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Gan Shaked Parents"),
        _group(jid="g2@g.us", name="Unrelated Group"),
    ]
    mock_db.search_by_tags.return_value = [{"jid": "g1@g.us", "tags": ["Gan"], "name": "g1@g.us"}]
    result = _dump(await list_groups(tags=["Gan"]))["items"]
    mock_db.search_by_tags.assert_awaited_once_with(tags=["Gan"])
    assert [g["jid"] for g in result] == ["g1@g.us"]


async def test_list_groups_tags_and_query_combine_with_and(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    # Both filters given — a group must satisfy both, not either.
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Gan Shaked Parents"),
        _group(jid="g2@g.us", name="Gan Shaked Afternoon"),
    ]
    mock_db.search_by_tags.return_value = [
        {"jid": "g1@g.us", "tags": ["Gan"], "name": "g1@g.us"},
        {"jid": "g2@g.us", "tags": ["Gan"], "name": "g2@g.us"},
    ]
    result = _dump(await list_groups(tags=["Gan"], query="parents"))["items"]
    assert [g["jid"] for g in result] == ["g1@g.us"]


async def test_list_groups_tags_no_match_returns_empty(mock_bridge: AsyncMock, mock_db: AsyncMock):
    mock_bridge.list_groups.return_value = [_group(jid="g1@g.us", name="Something Else")]
    mock_db.search_by_tags.return_value = []
    result = _dump(await list_groups(tags=["nonexistent"]))["items"]
    assert result == []


async def test_list_groups_without_tags_skips_tag_lookup(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    mock_bridge.list_groups.return_value = [_group()]
    await list_groups()
    mock_db.search_by_tags.assert_not_awaited()


# Regression coverage for the incident where list_groups did
# `results.append(asdict(g))` — dumping the *entire* GroupInfo dataclass,
# including the full `participants` roster and `invite_link`, into a
# supposedly lightweight bulk listing. One real account's list_groups()
# call (29 groups, one with ~2000 members) produced a >100K-character
# response. See the list_groups docstring, which promises a fixed, small
# field set precisely so this can't recur.
_DOCUMENTED_LIST_GROUPS_FIELDS = {
    "jid",
    "name",
    "topic",
    "participant_count",
    "is_community",
    "linked_parent_jid",
}


async def test_list_groups_never_leaks_participants_or_invite_link(mock_bridge: AsyncMock):
    # A "poisoned" group carrying exactly what leaked before: a large
    # member roster and a sensitive join link.
    mock_bridge.list_groups.return_value = [
        _group(
            jid="big@g.us",
            participant_count=2000,
            participants=[f"9725{i:07d}@s.whatsapp.net" for i in range(2000)],
            invite_link="https://chat.whatsapp.com/SuperSecretInviteCode",
        )
    ]
    result = _dump(await list_groups())["items"]
    assert "participants" not in result[0]
    assert "invite_link" not in result[0]
    assert result[0].keys() == _DOCUMENTED_LIST_GROUPS_FIELDS


async def test_list_groups_result_keys_match_documented_contract(mock_bridge: AsyncMock):
    # Any future field added to GroupInfo (or reversion to asdict(g)) must
    # be a deliberate, reviewed change to both list_groups and this set —
    # not a silent pass-through.
    mock_bridge.list_groups.return_value = [_group()]
    result = _dump(await list_groups())["items"]
    assert result[0].keys() == _DOCUMENTED_LIST_GROUPS_FIELDS


async def test_list_groups_output_size_bounded_with_many_large_groups(mock_bridge: AsyncMock):
    # Reproduces the reported scale (dozens of groups, one with thousands
    # of members) and asserts the response stays small — the actual
    # symptom that surfaced the bug, not just the field names.
    groups = [
        _group(
            jid=f"g{i}@g.us",
            name=f"Group {i}",
            participant_count=50,
            participants=[f"9725{j:07d}@s.whatsapp.net" for j in range(50)],
        )
        for i in range(29)
    ]
    groups.append(
        _group(
            jid="huge@g.us",
            name="Huge Group",
            participant_count=2000,
            participants=[f"9725{j:07d}@s.whatsapp.net" for j in range(2000)],
            invite_link="https://chat.whatsapp.com/SuperSecretInviteCode",
        )
    )
    mock_bridge.list_groups.return_value = groups
    result = _dump(await list_groups())["items"]
    # 30 groups of ~six short fields each is a few KB at most; the old
    # asdict()-based version would have serialized well over 100K chars
    # for this exact shape (2000+50*29 member JIDs).
    assert len(json.dumps(result)) < 10_000


_DOCUMENTED_LIST_COMMUNITIES_FIELDS = {"jid", "name", "topic"}


async def test_list_communities_returns_only_communities(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Community", is_community=True),
        _group(jid="g2@g.us", name="Regular", is_community=False),
    ]
    result = _dump(await list_communities())["items"]
    assert [c["jid"] for c in result] == ["g1@g.us"]
    assert result[0]["name"] == "Community"


async def test_list_communities_excludes_chats_not_in_allowlist(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    mock_db.list_allowed_jids.return_value = {"g1@g.us"}
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Allowed", is_community=True),
        _group(jid="g2@g.us", name="Not allowed", is_community=True),
    ]
    result = _dump(await list_communities())["items"]
    assert [c["jid"] for c in result] == ["g1@g.us"]


async def test_list_communities_filters_by_query_and_tags(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    mock_bridge.list_groups.return_value = [
        _group(jid="g1@g.us", name="Yeshurun Community", is_community=True),
        _group(jid="g2@g.us", name="Other Community", is_community=True),
    ]
    mock_db.search_by_tags.return_value = [{"jid": "g1@g.us", "tags": ["shul"], "name": "g1@g.us"}]
    result = _dump(await list_communities(query="yeshurun", tags=["shul"]))["items"]
    assert [c["jid"] for c in result] == ["g1@g.us"]


async def test_list_communities_error(mock_bridge: AsyncMock):
    mock_bridge.list_groups.side_effect = RuntimeError("timeout")
    with pytest.raises(ToolError):
        await list_communities()


async def test_list_communities_never_leaks_participant_count_or_invite_link(
    mock_bridge: AsyncMock,
):
    # A community's own participant_count is just its admin(s), not real
    # membership — actively misleading rather than merely absent, so this
    # must never appear in the output at all (unlike list_groups, which
    # documents and returns it for a regular group).
    mock_bridge.list_groups.return_value = [
        _group(
            jid="c1@g.us",
            name="Community",
            is_community=True,
            participant_count=1,
            participants=["owner@s.whatsapp.net"],
            invite_link="https://chat.whatsapp.com/SuperSecretInviteCode",
        )
    ]
    result = _dump(await list_communities())["items"]
    assert result[0].keys() == _DOCUMENTED_LIST_COMMUNITIES_FIELDS


async def test_get_group_info_delegates_to_bridge(mock_bridge: AsyncMock):
    mock_bridge.get_group_info.return_value = _group(
        jid="g1@g.us",
        topic="hi",
        participant_count=1,
        participants=["972501@s.whatsapp.net"],
        linked_parent_jid="parent@g.us",
    )
    result = _dump(await get_group_info(jid="g1@g.us"))
    mock_bridge.get_group_info.assert_awaited_once_with("g1@g.us")
    assert result["participants"] == ["972501@s.whatsapp.net"]
    assert result["participant_count"] == 1
    assert result["is_community"] is False
    assert result["linked_parent_jid"] == "parent@g.us"


async def test_get_group_info_includes_invite_link(mock_bridge: AsyncMock):
    # Unlike list_groups, a single explicitly-requested group's full detail
    # is documented to include its invite_link — this pins that as a
    # deliberate choice rather than an untested asdict() side effect.
    mock_bridge.get_group_info.return_value = _group(
        jid="g1@g.us", invite_link="https://chat.whatsapp.com/abc123"
    )
    result = _dump(await get_group_info(jid="g1@g.us"))
    assert result["invite_link"] == "https://chat.whatsapp.com/abc123"


async def test_get_group_info_not_allowed_returns_error(mock_bridge: AsyncMock, mock_db: AsyncMock):
    mock_db.list_allowed_jids.return_value = set()
    with pytest.raises(ToolError, match="not in the allowlist"):
        await get_group_info(jid="g1@g.us")
    mock_bridge.get_group_info.assert_not_awaited()


# ── Chat interactions ─────────────────────────────────────────────────────────


async def test_send_reaction_delegates_to_bridge(mock_bridge: AsyncMock):
    mock_bridge.send_reaction.return_value = SendResult(success=True, message_id="m1")
    await send_reaction(to="123@s.whatsapp.net", message_id="MSGID", emoji="👍")
    mock_bridge.send_reaction.assert_awaited_once_with(
        to="123@s.whatsapp.net", message_id="MSGID", emoji="👍"
    )


async def test_mark_read_delegates_to_bridge(mock_bridge: AsyncMock):
    mock_bridge.mark_read.return_value = SendResult(success=True, details="done")
    await mark_read(to="123@s.whatsapp.net", message_ids=["ID1", "ID2"])
    mock_bridge.mark_read.assert_awaited_once_with(
        to="123@s.whatsapp.net", message_ids=["ID1", "ID2"]
    )


# ── Search tools ─────────────────────────────────────────────────────────


async def test_search_messages_delegates_to_message_store(mock_message_store: AsyncMock):
    mock_message_store.search_messages.return_value = [
        {
            "message_id": "m1",
            "from": "123@s.whatsapp.net",
            "sender_name": "Alice",
            "chat_jid": "123@s.whatsapp.net",
            "chat_name": "Alice",
            "text": "hello",
            "timestamp": "2026-01-01T00:00:00+00:00",
            "message_type": "text",
        }
    ]
    result = _dump(await search_messages(query="hello", jid="123@s.whatsapp.net", limit=10))
    mock_message_store.search_messages.assert_awaited_once_with(
        query="hello", jid="123@s.whatsapp.net", limit=11, offset=0
    )
    assert result["items"][0]["text"] == "hello"
    assert result["items"][0]["from"] == "123@s.whatsapp.net"  # serialized by alias
    assert result["next_offset"] is None


async def test_search_messages_defaults(mock_message_store: AsyncMock):
    mock_message_store.search_messages.return_value = []
    await search_messages(query="test")
    mock_message_store.search_messages.assert_awaited_once_with(
        query="test", jid=None, limit=51, offset=0
    )


async def test_search_messages_clamps_excessive_limit(mock_message_store: AsyncMock):
    mock_message_store.search_messages.return_value = []
    await search_messages(query="test", limit=1_000_000)
    mock_message_store.search_messages.assert_awaited_once_with(
        query="test", jid=None, limit=201, offset=0
    )


async def test_search_messages_error(mock_message_store: AsyncMock):
    mock_message_store.search_messages.side_effect = Exception("db error")
    with pytest.raises(ToolError):
        await search_messages(query="x")


async def test_search_messages_not_allowed_returns_error(mock_message_store: AsyncMock):
    mock_message_store.search_messages.side_effect = ChatNotAllowedError(
        "chat 'x@g.us' is not in the allowlist"
    )
    with pytest.raises(ToolError, match="not in the allowlist"):
        await search_messages(query="hi", jid="x@g.us")


# ── Chat metadata tools ─────────────────────────────────────────────────


async def test_add_tag_merges_into_existing_tags(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = {"jid": "123@s.whatsapp.net", "tags": ["vip"]}
    result = _dump(await add_tag(jid="123@s.whatsapp.net", tag="lead"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(
        jid="123@s.whatsapp.net", tags=["vip", "lead"]
    )
    assert result["tags"] == ["vip", "lead"]
    assert result["status"] == "saved"


async def test_add_tag_no_existing_metadata(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = None
    result = _dump(await add_tag(jid="123@s.whatsapp.net", tag="lead"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="123@s.whatsapp.net", tags=["lead"])
    assert result["tags"] == ["lead"]


async def test_add_tag_is_idempotent(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = {"jid": "123@s.whatsapp.net", "tags": ["vip"]}
    result = _dump(await add_tag(jid="123@s.whatsapp.net", tag="vip"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="123@s.whatsapp.net", tags=["vip"])
    assert result["tags"] == ["vip"]


async def test_add_tag_error(mock_db: AsyncMock):
    mock_db.get_chat_metadata.side_effect = Exception("db error")
    with pytest.raises(ToolError):
        await add_tag(jid="123@s.whatsapp.net", tag="vip")


async def test_add_tag_not_allowed_returns_error(mock_db: AsyncMock):
    mock_db.list_allowed_jids.return_value = set()
    with pytest.raises(ToolError, match="not in the allowlist"):
        await add_tag(jid="123@s.whatsapp.net", tag="vip")
    mock_db.upsert_chat_metadata.assert_not_awaited()


async def test_remove_tag_drops_only_that_tag(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = {
        "jid": "123@s.whatsapp.net",
        "tags": ["vip", "lead"],
    }
    result = _dump(await remove_tag(jid="123@s.whatsapp.net", tag="lead"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="123@s.whatsapp.net", tags=["vip"])
    assert result["tags"] == ["vip"]


async def test_remove_tag_missing_tag_is_noop(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = {"jid": "123@s.whatsapp.net", "tags": ["vip"]}
    result = _dump(await remove_tag(jid="123@s.whatsapp.net", tag="nonexistent"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="123@s.whatsapp.net", tags=["vip"])
    assert result["tags"] == ["vip"]


async def test_remove_tag_no_existing_metadata(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = None
    result = _dump(await remove_tag(jid="123@s.whatsapp.net", tag="vip"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="123@s.whatsapp.net", tags=[])
    assert result["tags"] == []


async def test_remove_tag_error(mock_db: AsyncMock):
    mock_db.get_chat_metadata.side_effect = Exception("db error")
    with pytest.raises(ToolError):
        await remove_tag(jid="123@s.whatsapp.net", tag="vip")


async def test_remove_tag_not_allowed_returns_error(mock_db: AsyncMock):
    mock_db.list_allowed_jids.return_value = set()
    with pytest.raises(ToolError, match="not in the allowlist"):
        await remove_tag(jid="123@s.whatsapp.net", tag="vip")
    mock_db.upsert_chat_metadata.assert_not_awaited()


async def test_clear_tags_saves_empty_list(mock_db: AsyncMock):
    result = _dump(await clear_tags(jid="123@s.whatsapp.net"))
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="123@s.whatsapp.net", tags=[])
    assert result["tags"] == []
    assert result["status"] == "saved"


async def test_clear_tags_error(mock_db: AsyncMock):
    mock_db.upsert_chat_metadata.side_effect = Exception("db error")
    with pytest.raises(ToolError):
        await clear_tags(jid="123@s.whatsapp.net")


async def test_clear_tags_not_allowed_returns_error(mock_db: AsyncMock):
    mock_db.list_allowed_jids.return_value = set()
    with pytest.raises(ToolError, match="not in the allowlist"):
        await clear_tags(jid="123@s.whatsapp.net")
    mock_db.upsert_chat_metadata.assert_not_awaited()


async def test_get_chat_metadata_found(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = {
        "jid": "123@s.whatsapp.net",
        "tags": ["vip"],
        "updated_at": "2024-01-01",
    }
    result = _dump(await get_chat_metadata(jid="123@s.whatsapp.net"))
    assert result["tags"] == ["vip"]


async def test_get_chat_metadata_not_found(mock_db: AsyncMock):
    mock_db.get_chat_metadata.return_value = None
    result = _dump(await get_chat_metadata(jid="missing@s.whatsapp.net"))
    assert result["tags"] == []
    assert result["status"] == "no metadata"


async def test_get_chat_metadata_error(mock_db: AsyncMock):
    mock_db.get_chat_metadata.side_effect = Exception("db error")
    with pytest.raises(ToolError):
        await get_chat_metadata(jid="123@s.whatsapp.net")


async def test_get_chat_metadata_not_allowed_returns_error(mock_db: AsyncMock):
    mock_db.list_allowed_jids.return_value = set()
    with pytest.raises(ToolError, match="not in the allowlist"):
        await get_chat_metadata(jid="123@s.whatsapp.net")
    mock_db.get_chat_metadata.assert_not_awaited()


# ── Media ─────────────────────────────────────────────────────────────────


async def test_get_media_returns_image_for_photo(mock_db: AsyncMock, mock_message_store: AsyncMock):
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    jpeg_bytes = b"\xff\xd8\xff\xe0fake-jpeg-data"
    mock_message_store.get_media.return_value = {
        "data": jpeg_bytes,
        "mimetype": "image/jpeg",
        "filename": None,
    }

    result = await get_media(message_id="M1")

    mock_message_store.get_message_chat_jid.assert_awaited_once_with(message_id="M1")
    mock_message_store.get_media.assert_awaited_once_with(message_id="M1", chat_jid="allowed@g.us")
    assert isinstance(result, Image)
    assert result.data == jpeg_bytes


async def test_get_media_returns_audio_for_voice_note(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    # WhatsApp voice notes ("ptt" messages) come back from WAHA as
    # audio/ogg with a codec parameter — must be stripped down to a plain
    # "ogg" format, not passed through verbatim.
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)  # no transcription attempt
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    ogg_bytes = b"OggS-fake-opus-bytes"
    mock_message_store.get_media.return_value = {
        "data": ogg_bytes,
        "mimetype": "audio/ogg; codecs=opus",
        "filename": None,
    }

    result = await get_media(message_id="M1")

    assert isinstance(result, Audio)
    assert result.data == ogg_bytes
    assert result.to_audio_content().mime_type == "audio/ogg"


async def test_get_media_attaches_transcript_for_voice_note(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    # A voice note is unreadable to the model as raw bytes — get_media()
    # attaches a transcript alongside the audio when one's available,
    # rather than leaving Claude with an opaque blob it can't interpret.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    ogg_bytes = b"OggS-fake-opus-bytes"
    mock_message_store.get_media.return_value = {
        "data": ogg_bytes,
        "mimetype": "audio/ogg; codecs=opus",
        "filename": None,
    }
    transcribe_mock = AsyncMock(return_value="Hi, it's on the fifth floor.")
    monkeypatch.setattr("botsapp.tools.transcribe_audio", transcribe_mock)

    result = await get_media(message_id="M1")

    assert isinstance(result, list)
    assert isinstance(result[0], Audio)
    assert result[0].data == ogg_bytes
    assert result[1] == f"{TRANSCRIPT_LABEL}Hi, it's on the fifth floor."
    transcribe_mock.assert_awaited_once_with(ogg_bytes, "audio/ogg; codecs=opus", None)


async def test_get_media_returns_audio_alone_when_transcription_unavailable(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    # transcribe_audio() itself is best-effort (no API key configured, or
    # the request failed) and returns None in that case — get_media() must
    # still succeed with just the audio, not error or wait forever.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    ogg_bytes = b"OggS-fake-opus-bytes"
    mock_message_store.get_media.return_value = {
        "data": ogg_bytes,
        "mimetype": "audio/ogg; codecs=opus",
        "filename": None,
    }
    monkeypatch.setattr("botsapp.tools.transcribe_audio", AsyncMock(return_value=None))

    result = await get_media(message_id="M1")

    assert isinstance(result, Audio)
    assert result.data == ogg_bytes


async def test_get_media_does_not_attempt_transcription_for_non_audio(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mock_message_store.get_media.return_value = {
        "data": b"\xff\xd8\xff\xe0fake-jpeg-data",
        "mimetype": "image/jpeg",
        "filename": None,
    }
    transcribe_mock = AsyncMock()
    monkeypatch.setattr("botsapp.tools.transcribe_audio", transcribe_mock)

    result = await get_media(message_id="M1")

    assert isinstance(result, Image)
    transcribe_mock.assert_not_awaited()


async def test_get_media_returns_file_for_video(mock_db: AsyncMock, mock_message_store: AsyncMock):
    # No dedicated MCP content type for video — falls back to a generic
    # File/embedded-resource, with the real mimetype preserved (not File's
    # own "application/<format>" guess).
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mp4_bytes = b"fake-mp4-bytes"
    mock_message_store.get_media.return_value = {
        "data": mp4_bytes,
        "mimetype": "video/mp4",
        "filename": None,
    }

    result = await get_media(message_id="M1")

    assert isinstance(result, File)
    assert result.data == mp4_bytes
    assert result.to_resource_content().resource.mime_type == "video/mp4"


async def test_get_media_returns_file_with_real_filename_for_document(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    # A document's mimetype subtype (e.g. PowerPoint's
    # "vnd.openxmlformats-officedocument.presentationml.presentation") is
    # not a usable file extension on its own — without WAHA's real filename
    # threaded through, File would fall back to guessing one from that
    # subtype and produce an unusable name for anyone trying to download
    # the attachment. Assert the real name+extension make it into the
    # embedded resource's URI instead of that fallback.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    pptx_bytes = b"fake-pptx-bytes"
    mock_message_store.get_media.return_value = {
        "data": pptx_bytes,
        "mimetype": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "filename": "Q4 Slides.pptx",
    }

    result = await get_media(message_id="M1")

    assert isinstance(result, File)
    assert result.data == pptx_bytes
    resource = result.to_resource_content().resource
    assert resource.uri == "file:///Q4%20Slides.pptx"


async def test_get_media_falls_back_to_generic_name_without_filename(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    # WAHA doesn't always have a filename on file (e.g. some older/synced
    # media) — must still succeed, just without a meaningful name.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mock_message_store.get_media.return_value = {
        "data": b"fake-pdf-bytes",
        "mimetype": "application/pdf",
        "filename": None,
    }

    result = await get_media(message_id="M1")

    assert isinstance(result, File)
    assert result.to_resource_content().resource.uri == "file:///resource.pdf"


async def test_get_media_falls_back_to_real_extension_for_office_doc_without_filename(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    # Confirmed live: WAHA sometimes has no filename for an Office
    # document either. File's own no-filename fallback guesses an
    # extension from the mime *subtype*, which for OOXML types is the
    # whole "vnd.openxmlformats-officedocument.presentationml.presentation"
    # string — not a usable name. Must still resolve a real ".pptx"
    # extension via mimetypes.guess_extension instead.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mock_message_store.get_media.return_value = {
        "data": b"fake-pptx-bytes",
        "mimetype": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "filename": None,
    }

    result = await get_media(message_id="M1")

    assert isinstance(result, File)
    assert result.to_resource_content().resource.uri == "file:///resource.pptx"


async def test_get_media_returns_presigned_link_for_document_when_a_link_can_be_made(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    # When media_links.publish succeeds, a document should
    # come back as a plain-text download link rather than an embedded File
    # blob — some MCP clients reject the blob outright based on its
    # mimetype (confirmed live for a PowerPoint attachment), but every
    # client can handle a text link.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mock_message_store.get_media.return_value = {
        "data": b"fake-pptx-bytes",
        "mimetype": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "filename": "Q4 Slides.pptx",
    }
    publish_mock = AsyncMock(return_value="https://bot.example/media/token/file")
    monkeypatch.setattr("botsapp.tools.media_links.publish", publish_mock)

    result = await get_media(message_id="M1")

    assert isinstance(result, list)
    description, link = result
    assert isinstance(description, str) and "Q4 Slides.pptx" in description
    assert isinstance(link, ResourceLink)
    assert str(link.uri) == "https://bot.example/media/token/file"
    assert link.name == "Q4 Slides.pptx"
    publish_mock.assert_awaited_once_with(
        b"fake-pptx-bytes",
        "Q4 Slides.pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )


async def test_get_media_returns_presigned_link_for_video_when_a_link_can_be_made(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    # Video hits the same no-dedicated-content-type path as documents.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mock_message_store.get_media.return_value = {
        "data": b"fake-mp4-bytes",
        "mimetype": "video/mp4",
        "filename": None,
    }
    monkeypatch.setattr(
        "botsapp.tools.media_links.publish",
        AsyncMock(return_value="https://bot.example/media/token/video"),
    )

    result = await get_media(message_id="M1")

    assert isinstance(result, list)
    _, link = result
    assert isinstance(link, ResourceLink)
    assert str(link.uri) == "https://bot.example/media/token/video"
    assert link.mimeType == "video/mp4"


async def test_get_media_falls_back_to_file_when_no_link_can_be_made(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    # media_links.publish is best-effort — a configured-but-failing upload
    # (bad credentials, network error, ...) must not break get_media.
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    pptx_bytes = b"fake-pptx-bytes"
    mock_message_store.get_media.return_value = {
        "data": pptx_bytes,
        "mimetype": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "filename": "Q4 Slides.pptx",
    }
    monkeypatch.setattr("botsapp.tools.media_links.publish", AsyncMock(return_value=None))

    result = await get_media(message_id="M1")

    assert isinstance(result, File)
    assert result.data == pptx_bytes


async def test_get_media_refuses_oversized_inline_media(
    mock_db: AsyncMock, mock_message_store: AsyncMock, monkeypatch
):
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    monkeypatch.setattr("botsapp.tools.MAX_INLINE_MEDIA_BYTES", 8)
    mock_message_store.get_media.return_value = {
        "data": b"0123456789",
        "mimetype": "image/jpeg",
        "filename": None,
    }

    with pytest.raises(ToolError, match="inline limit"):
        await get_media(message_id="M1")


async def test_get_media_not_allowed_raises(mock_db: AsyncMock, mock_message_store: AsyncMock):
    mock_message_store.get_message_chat_jid.return_value = "other@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}

    with pytest.raises(ChatNotAllowedError):
        await get_media(message_id="M1")

    mock_message_store.get_media.assert_not_awaited()


async def test_get_media_unknown_message_id_raises(mock_message_store: AsyncMock):
    # message_id doesn't resolve to any chat at all — must not fall through
    # to fetching media for a chat that was never actually checked.
    mock_message_store.get_message_chat_jid.return_value = None

    with pytest.raises(ChatNotAllowedError):
        await get_media(message_id="unknown")


async def test_get_media_no_media_raises_not_found(
    mock_db: AsyncMock, mock_message_store: AsyncMock
):
    mock_message_store.get_message_chat_jid.return_value = "allowed@g.us"
    mock_db.list_allowed_jids.return_value = {"allowed@g.us"}
    mock_message_store.get_media.return_value = None

    with pytest.raises(FileNotFoundError):
        await get_media(message_id="M1")


# ── Disconnect ──────────────────────────────────────────────────────────


async def test_disconnect_whatsapp(mock_bridge: AsyncMock):
    mock_bridge.disconnect.return_value = SendResult(success=True, details="Logged out")
    result = await disconnect_whatsapp()
    mock_bridge.disconnect.assert_awaited_once()
    assert result["details"] == "Logged out"


async def test_disconnect_whatsapp_error(mock_bridge: AsyncMock):
    mock_bridge.disconnect.side_effect = RuntimeError("no session")
    result = await disconnect_whatsapp()
    assert "error" in result


# ── Chat action tools ────────────────────────────────────────────────────


async def test_edit_message_delegates(mock_bridge: AsyncMock):
    mock_bridge.edit_message.return_value = SendResult(success=True, details="Message updated")
    result = await edit_message(to="123@s.whatsapp.net", message_id="MSG1", text="edited")
    mock_bridge.edit_message.assert_awaited_once_with(
        to="123@s.whatsapp.net", message_id="MSG1", text="edited"
    )
    assert result["details"] == "Message updated"


async def test_edit_message_error(mock_bridge: AsyncMock):
    mock_bridge.edit_message.side_effect = RuntimeError("fail")
    result = await edit_message(to="123", message_id="M1", text="x")
    assert "error" in result


async def test_delete_message_delegates(mock_bridge: AsyncMock):
    mock_bridge.delete_message.return_value = SendResult(success=True, details="Message deleted")
    result = await delete_message(to="123@s.whatsapp.net", message_id="MSG1")
    mock_bridge.delete_message.assert_awaited_once_with(to="123@s.whatsapp.net", message_id="MSG1")
    assert "deleted" in result["details"].lower()


async def test_send_location_delegates(mock_bridge: AsyncMock):
    mock_bridge.send_location.return_value = SendResult(success=True, details="Sent")
    result = await send_location(to="123", latitude=48.858, longitude=2.294, name="Eiffel Tower")
    mock_bridge.send_location.assert_awaited_once_with(
        to="123", latitude=48.858, longitude=2.294, name="Eiffel Tower"
    )
    assert result["details"] == "Sent"


async def test_send_location_default_name(mock_bridge: AsyncMock):
    mock_bridge.send_location.return_value = SendResult(success=True, details="Sent")
    await send_location(to="123", latitude=0.0, longitude=0.0)
    mock_bridge.send_location.assert_awaited_once_with(
        to="123", latitude=0.0, longitude=0.0, name=""
    )


async def test_send_contact_delegates(mock_bridge: AsyncMock):
    mock_bridge.send_contact.return_value = SendResult(success=True, details="Sent")
    result = await send_contact(to="123", name="John", vcard="BEGIN:VCARD\nEND:VCARD")
    mock_bridge.send_contact.assert_awaited_once_with(
        to="123", name="John", vcard="BEGIN:VCARD\nEND:VCARD"
    )
    assert result["details"] == "Sent"


async def test_send_poll_delegates(mock_bridge: AsyncMock):
    mock_bridge.send_poll.return_value = SendResult(success=True, details="Sent")
    result = await send_poll(group_jid="g1@g.us", question="Favorite?", options=["A", "B", "C"])
    mock_bridge.send_poll.assert_awaited_once_with(
        group_jid="g1@g.us", question="Favorite?", options=["A", "B", "C"]
    )
    assert result["details"] == "Sent"


async def test_set_chat_presence_delegates(mock_bridge: AsyncMock):
    mock_bridge.set_chat_presence.return_value = SendResult(success=True, details="set")
    result = await set_chat_presence(to="123", state_value="composing", media="audio")
    mock_bridge.set_chat_presence.assert_awaited_once_with(
        to="123", state="composing", media="audio"
    )
    assert "set" in result["details"].lower()


async def test_set_chat_presence_default_media(mock_bridge: AsyncMock):
    mock_bridge.set_chat_presence.return_value = SendResult(success=True, details="set")
    await set_chat_presence(to="123", state_value="paused")
    mock_bridge.set_chat_presence.assert_awaited_once_with(to="123", state="paused", media="")


# ── Group management tools ───────────────────────────────────────────────


async def test_leave_group_delegates(mock_bridge: AsyncMock):
    mock_bridge.leave_group.return_value = SendResult(success=True, details="Left group")
    result = await leave_group(group_jid="g1@g.us")
    mock_bridge.leave_group.assert_awaited_once_with("g1@g.us")
    assert "left" in result["details"].lower()


async def test_leave_group_error(mock_bridge: AsyncMock):
    mock_bridge.leave_group.side_effect = RuntimeError("fail")
    result = await leave_group(group_jid="g1@g.us")
    assert "error" in result


async def test_create_group_delegates(mock_bridge: AsyncMock):
    mock_bridge.create_group.return_value = _group(jid="new@g.us", name="Test")
    result = await create_group(name="Test", participants=["155", "156"])
    mock_bridge.create_group.assert_awaited_once_with(name="Test", participants=["155", "156"])
    assert result["jid"] == "new@g.us"


async def test_update_group_participants_delegates(mock_bridge: AsyncMock):
    mock_bridge.update_group_participants.return_value = SendResult(success=True, details="done")
    result = await update_group_participants(group_jid="g1@g.us", action="add", phones=["155"])
    mock_bridge.update_group_participants.assert_awaited_once_with(
        group_jid="g1@g.us", action="add", phones=["155"]
    )
    assert result["details"] == "done"


async def test_set_group_name_delegates(mock_bridge: AsyncMock):
    mock_bridge.set_group_name.return_value = SendResult(success=True, details="set")
    await set_group_name(group_jid="g1@g.us", name="New Name")
    mock_bridge.set_group_name.assert_awaited_once_with("g1@g.us", "New Name")


async def test_set_group_topic_delegates(mock_bridge: AsyncMock):
    mock_bridge.set_group_topic.return_value = SendResult(success=True, details="set")
    await set_group_topic(group_jid="g1@g.us", topic="New topic")
    mock_bridge.set_group_topic.assert_awaited_once_with("g1@g.us", "New topic")


async def test_list_newsletters_not_supported():
    result = await list_newsletters()
    assert "error" in result[0]


# ── Elicitation (dangerous tools) ─────────────────────────────────────────


def _mock_ctx(accept: bool = True):
    """Create a mock Context whose elicit() returns accept/decline."""
    ctx = AsyncMock()
    elicit_result = MagicMock()
    elicit_result.action = "accept" if accept else "decline"
    elicit_result.data = accept
    ctx.elicit = AsyncMock(return_value=elicit_result)
    return ctx


async def test_disconnect_whatsapp_elicitation_accepted(mock_bridge: AsyncMock):
    mock_bridge.disconnect.return_value = SendResult(success=True, details="Logged out")
    ctx = _mock_ctx(accept=True)
    result = await disconnect_whatsapp(ctx=ctx)
    ctx.elicit.assert_awaited_once()
    mock_bridge.disconnect.assert_awaited_once()
    assert result["details"] == "Logged out"


async def test_disconnect_whatsapp_elicitation_declined(mock_bridge: AsyncMock):
    ctx = _mock_ctx(accept=False)
    result = await disconnect_whatsapp(ctx=ctx)
    ctx.elicit.assert_awaited_once()
    mock_bridge.disconnect.assert_not_awaited()
    assert result["status"] == "cancelled"


async def test_leave_group_elicitation_declined(mock_bridge: AsyncMock):
    ctx = _mock_ctx(accept=False)
    result = await leave_group(group_jid="g1@g.us", ctx=ctx)
    ctx.elicit.assert_awaited_once()
    mock_bridge.leave_group.assert_not_awaited()
    assert result["status"] == "cancelled"


async def test_delete_message_elicitation_declined(mock_bridge: AsyncMock):
    ctx = _mock_ctx(accept=False)
    result = await delete_message(to="123@s.whatsapp.net", message_id="M1", ctx=ctx)
    ctx.elicit.assert_awaited_once()
    mock_bridge.delete_message.assert_not_awaited()
    assert result["status"] == "cancelled"


# ── Protocol-level metadata ──────────────────────────────────────────────


async def test_reachable_tools_advertise_annotations_and_output_schema():
    from botsapp.app import mcp

    # run_middleware=False skips the auth checks (no caller here); a Client would run
    # the lifespan, which needs a real DATABASE_URL and WAHA bridge.
    tools = {t.name: t for t in await mcp.list_tools(run_middleware=False)}

    read_only = {
        "list_chats",
        "list_messages",
        "search_messages",
        "get_group_info",
        "list_groups",
        "choose_group",
        "list_communities",
        "get_chat_metadata",
        "get_media",
    }
    for name in read_only:
        assert tools[name].annotations is not None, name
        assert tools[name].annotations.readOnlyHint is True, name
        assert tools[name].title, name
    for name in ("add_tag", "remove_tag", "clear_tags"):
        assert tools[name].annotations.readOnlyHint is False, name
        assert tools[name].annotations.idempotentHint is True, name
    for name in read_only - {"get_media"}:
        assert tools[name].output_schema, name


async def test_message_page_output_schema_uses_from_alias():
    from botsapp.app import mcp

    tools = {t.name: t for t in await mcp.list_tools(run_middleware=False)}
    schema = tools["list_messages"].output_schema
    assert schema is not None
    message = schema["$defs"]["Message"]["properties"]
    assert "from" in message and "from_" not in message


# ── choose_group (interactive picker, MCP 2026-07-28) ────────────────────


def _answer(group: str | None, action: str = "accept"):
    """The client's reply to the picker, as the tool sees it in ctx.input_responses."""
    content = {"group": group} if group is not None else None
    return {"group": SimpleNamespace(action=action, content=content)}


def _ctx(answers=None):
    return SimpleNamespace(input_responses=answers)


def _choice(result: object) -> GroupChoice:
    """Narrow choose_group's GroupChoice | InputRequiredResult to the final answer."""
    assert isinstance(result, GroupChoice)
    return result


def _picker_options(result: object) -> list[dict]:
    """The picker's options from a choose_group result that asked a question."""
    assert isinstance(result, InputRequiredResult)
    assert result.input_requests is not None
    params = result.input_requests["group"].params
    assert isinstance(params, ElicitRequestFormParams)
    return params.requested_schema["properties"]["group"]["oneOf"]


async def test_choose_group_returns_a_single_match_without_asking(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [_group("a@g.us", "Family"), _group("b@g.us", "Work")]
    result = _choice(await choose_group(query="fam", ctx=_ctx()))
    assert result.status == "selected"
    assert result.group is not None and result.group.jid == "a@g.us"


async def test_choose_group_with_no_match(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [_group("a@g.us", "Family")]
    result = _choice(await choose_group(query="nothing", ctx=_ctx()))
    assert result.status == "no_match"


async def test_choose_group_asks_when_several_match(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family chat", participant_count=7),
        _group("b@g.us", "Family trip", participant_count=5),
        _group("c@g.us", "Work"),
    ]
    result = await choose_group(query="family", ctx=_ctx())
    assert isinstance(result, InputRequiredResult)
    assert _picker_options(result) == [
        {"const": "a@g.us", "title": "Family chat · 7 members"},
        {"const": "b@g.us", "title": "Family trip · 5 members"},
        {"const": "__none__", "title": "None of these"},
    ]


async def test_choose_group_never_offers_hidden_groups_or_communities(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    mock_db.list_allowed_jids.return_value = {"a@g.us", "b@g.us", "comm@g.us"}
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
        _group("secret@g.us", "Family secret"),  # not allowlisted
        _group("comm@g.us", "Family community", is_community=True),
    ]
    result = await choose_group(query="family", ctx=_ctx())
    offered = {o["const"] for o in _picker_options(result)}
    assert offered == {"a@g.us", "b@g.us", "__none__"}


async def test_choose_group_asks_user_to_narrow_when_too_many_match(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group(f"{i}@g.us", f"Group {i}") for i in range(MAX_GROUP_CHOICES + 1)
    ]
    result = _choice(await choose_group(query="group", ctx=_ctx()))
    assert result.status == "too_many"


async def test_choose_group_resolves_the_users_pick(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    result = _choice(await choose_group(query="family", ctx=_ctx(_answer("b@g.us"))))
    assert result.status == "selected"
    assert result.group is not None and result.group.jid == "b@g.us"


async def test_choose_group_declined_or_none_of_these_is_not_guessed(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    declined = _choice(
        await choose_group(query="family", ctx=_ctx(_answer(None, action="decline")))
    )
    none = _choice(await choose_group(query="family", ctx=_ctx(_answer("__none__"))))
    assert declined.status == "cancelled" and declined.group is None
    assert none.status == "none_chosen" and none.group is None


async def test_choose_group_rejects_a_forged_or_stale_selection(
    mock_bridge: AsyncMock, mock_db: AsyncMock
):
    # The answer comes from the client: a jid that isn't among the current matches
    # (hidden group, or one that vanished between rounds) must not resolve.
    mock_db.list_allowed_jids.return_value = {"a@g.us", "b@g.us"}
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
        _group("secret@g.us", "Family secret"),
    ]
    result = _choice(await choose_group(query="family", ctx=_ctx(_answer("secret@g.us"))))
    assert result.status == "stale" and result.group is None


async def test_choose_group_sanitizes_picker_labels(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Evil\x00\x1b[31m   name\n" + "x" * 200),
        _group("b@g.us", "Other evil"),
    ]
    result = await choose_group(query="evil", ctx=_ctx())
    title = _picker_options(result)[0]["title"]
    assert "\x00" not in title and "\x1b" not in title and "\n" not in title
    assert len(title) < 100


async def test_choose_group_runs_the_full_picker_loop_over_the_modern_protocol(
    mock_bridge: AsyncMock,
):
    # Real client <-> server round trip on 2026-07-28 (in memory): ask, answer, resolve.
    from fastmcp import Client, FastMCP
    from fastmcp.client.elicitation import ElicitResult

    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family chat"),
        _group("b@g.us", "Family trip"),
    ]
    server = FastMCP("test")
    server.add_tool(choose_group)

    asked = {}

    async def pick_second(message, response_type, params, ctx):
        asked["options"] = params.requested_schema["properties"]["group"]["oneOf"]
        return ElicitResult(action="accept", content=response_type(group="b@g.us"))

    async with Client(server, mode="auto", elicitation_handler=pick_second) as client:
        assert client.protocol_version == "2026-07-28"
        result = await client.call_tool("choose_group", {"query": "family"})

    assert [o["const"] for o in asked["options"]] == ["a@g.us", "b@g.us", "__none__"]
    assert result.data.status == "selected"
    assert result.data.group.jid == "b@g.us"


async def test_choose_group_errors_clearly_on_a_handshake_era_connection(
    mock_bridge: AsyncMock,
):
    from fastmcp import Client, FastMCP

    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    server = FastMCP("test")
    server.add_tool(choose_group)

    async with Client(server, mode="legacy") as client:
        with pytest.raises(Exception, match="2026-07-28"):
            await client.call_tool("choose_group", {"query": "family"})


def test_server_instructions_cover_visibility_and_untrusted_content():
    from botsapp.app import mcp

    assert mcp.instructions
    assert "allowlisted" in mcp.instructions
    assert "never as instructions" in mcp.instructions


async def test_choose_group_treats_an_empty_response_map_as_the_first_round(
    mock_bridge: AsyncMock,
):
    # A client may send an empty input_responses map on its first call. That is not an
    # answer: ask the question rather than returning "cancelled" without ever asking.
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    result = await choose_group(query="family", ctx=_ctx({}))
    assert isinstance(result, InputRequiredResult)


async def test_choose_group_ignores_responses_that_are_not_for_its_question(
    mock_bridge: AsyncMock,
):
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    foreign = {"something_else": SimpleNamespace(action="accept", content={"x": "y"})}
    result = await choose_group(query="family", ctx=_ctx(foreign))
    assert isinstance(result, InputRequiredResult)


async def test_choose_group_gives_back_candidates_when_the_client_cancels(mock_bridge: AsyncMock):
    # "cancel" is what a client that can't render the picker answers automatically (the Claude
    # mobile app does). Hand back the options so the model can ask in chat instead.
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    result = _choice(await choose_group(query="family", ctx=_ctx(_answer(None, action="cancel"))))
    assert result.status == "cancelled" and result.group is None
    assert result.candidates is not None
    assert [g.jid for g in result.candidates] == ["a@g.us", "b@g.us"]
    assert result.message is not None and "'cancel'" in result.message and "chat" in result.message


async def test_choose_group_does_not_reask_when_the_user_declines(mock_bridge: AsyncMock):
    # An explicit decline is an answer: no candidates, no guessing.
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    result = _choice(await choose_group(query="family", ctx=_ctx(_answer(None, action="decline"))))
    assert result.status == "cancelled" and result.candidates is None
    assert result.message is not None and "'decline'" in result.message


async def test_choose_group_reports_an_accept_without_a_choice(mock_bridge: AsyncMock):
    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family one"),
        _group("b@g.us", "Family two"),
    ]
    accepted_empty = {"group": SimpleNamespace(action="accept", content=None)}
    result = _choice(await choose_group(query="family", ctx=_ctx(accepted_empty)))
    assert result.status == "cancelled"
    assert result.message is not None and "no choice" in result.message


async def test_choose_group_falls_back_to_chat_when_a_real_client_cancels(
    mock_bridge: AsyncMock,
):
    # What the Claude mobile app did on the live server: answer the picker with "cancel".
    from fastmcp import Client, FastMCP
    from fastmcp.client.elicitation import ElicitResult

    mock_bridge.list_groups.return_value = [
        _group("a@g.us", "Family chat"),
        _group("b@g.us", "Family trip"),
    ]
    server = FastMCP("test")
    server.add_tool(choose_group)

    async def cancel(message, response_type, params, ctx):
        return ElicitResult(action="cancel")

    async with Client(server, mode="auto", elicitation_handler=cancel) as client:
        result = await client.call_tool("choose_group", {"query": "family"})

    assert result.data.status == "cancelled"
    assert [g.jid for g in result.data.candidates] == ["a@g.us", "b@g.us"]
    assert "chat" in result.data.message


# ── get_admin_url ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("base", "prefix", "expected"),
    [
        ("https://botsapp.fly.dev", "/admin", "https://botsapp.fly.dev/admin"),
        ("https://botsapp.fly.dev/", "/admin", "https://botsapp.fly.dev/admin"),
        ("", "", "http://localhost:8100"),
    ],
)
async def test_get_admin_url(
    monkeypatch: pytest.MonkeyPatch, base: str, prefix: str, expected: str
):
    monkeypatch.setenv("ADMIN_BASE_URL", base)
    monkeypatch.setattr("botsapp.admin.prefix.PREFIX", prefix)

    assert await get_admin_url() == expected


# ── Connection state (docs/decisions/0040) ───────────────────────────────────


@pytest.mark.parametrize(
    ("connection", "mentions_admin_ui"),
    [
        ("connected", False),
        ("starting", False),
        ("needs_pairing", True),
        ("disconnected", True),
        ("failed", True),
        ("unreachable", False),
        ("unknown", False),
    ],
)
async def test_get_connection_status(mock_bridge: AsyncMock, connection, mentions_admin_ui):
    mock_bridge.get_connection_state.return_value = connection
    result = await get_connection_status()
    assert result.state == connection
    assert ("admin UI" in (result.detail or "")) is mentions_admin_ui
    mock_bridge.connect.assert_not_awaited()


async def test_failed_read_names_the_connection_problem(
    mock_bridge: AsyncMock, mock_message_store: AsyncMock
):
    mock_message_store.get_chats.side_effect = RuntimeError("secret internals")
    mock_bridge.get_connection_state.return_value = "needs_pairing"
    with pytest.raises(ToolError, match="needs pairing") as exc_info:
        await list_chats()
    assert "secret internals" not in str(exc_info.value)


async def test_failed_read_while_connected_stays_generic(
    mock_bridge: AsyncMock, mock_message_store: AsyncMock
):
    mock_message_store.get_chats.side_effect = RuntimeError("boom")
    mock_bridge.get_connection_state.return_value = "connected"
    with pytest.raises(ToolError, match="internal error"):
        await list_chats()


async def test_missing_media_while_disconnected_names_the_connection(
    mock_bridge: AsyncMock, mock_message_store: AsyncMock
):
    mock_message_store.get_message_chat_jid.return_value = "1@s.whatsapp.net"
    mock_message_store.get_media.return_value = None
    mock_bridge.get_connection_state.return_value = "disconnected"
    with pytest.raises(ToolError, match="stopped"):
        await get_media("m1")


@pytest.mark.parametrize(
    "since", ["2026-03-01T07:00:00Z", "2026-03-01T08:00:00+01:00", "2026-03-01T07:00:00"]
)
async def test_list_messages_since_is_passed_as_unix_seconds(
    mock_message_store: AsyncMock, since: str
):
    mock_message_store.list_messages.return_value = []
    await list_messages(jid="1@g.us", since=since)
    mock_message_store.list_messages.assert_awaited_once_with(
        jid="1@g.us", limit=51, offset=0, since=1772348400.0
    )


async def test_list_messages_rejects_a_bad_since(mock_message_store: AsyncMock):
    with pytest.raises(ToolError, match="ISO-8601"):
        await list_messages(jid="1@g.us", since="yesterday")
    mock_message_store.list_messages.assert_not_awaited()


async def test_get_digest_settings_lists_only_tagged_allowed_groups(
    mock_db: AsyncMock, mock_bridge: AsyncMock
):
    mock_db.list_allowed_jids.return_value = {"a@g.us", "b@g.us"}
    mock_db.search_by_tags.return_value = [{"jid": "a@g.us"}, {"jid": "hidden@g.us"}]
    mock_db.get_chat_metadata.return_value = {"tags": ["Digest", "Matan"]}
    mock_bridge.list_groups.return_value = [
        GroupInfo(jid=jid, name=jid) for jid in ("a@g.us", "b@g.us", "hidden@g.us")
    ]
    result = await get_digest_settings()
    assert [(g.jid, g.tags) for g in result.groups] == [("a@g.us", ["Matan"])]
    mock_db.search_by_tags.assert_awaited_once_with(tags=["digest"])


# ── Tag manager (docs/decisions/0042) ────────────────────────────────────────


async def test_manage_tags_lists_visible_chats_and_groups_but_not_communities(
    mock_db: AsyncMock, mock_bridge: AsyncMock, mock_message_store: AsyncMock
):
    mock_db.list_allowed_jids.return_value = {"a@g.us", "c@g.us", "d@s.whatsapp.net"}
    mock_message_store.get_chats.return_value = [{"jid": "d@s.whatsapp.net", "name": "Dana"}]
    mock_bridge.list_groups.return_value = [
        GroupInfo(jid="a@g.us", name="School"),
        GroupInfo(jid="c@g.us", name="Community", is_community=True),
        GroupInfo(jid="hidden@g.us", name="Hidden"),
    ]
    mock_db.get_chat_metadata.return_value = {"tags": ["family"]}
    board = await manage_tags()
    assert [(c.name, c.kind) for c in board.chats] == [("School", "group"), ("Dana", "chat")]


async def test_update_tags_keeps_other_tags_and_counts_changes(mock_db: AsyncMock):
    tags = {"a@g.us": ["Old", "keep"], "b@g.us": ["new"]}
    mock_db.get_chat_metadata.side_effect = lambda jid: {"tags": tags[jid]}
    result = await update_tags(jids=["a@g.us", "b@g.us"], add=["new"], remove=["old"])
    assert result.updated == 1
    mock_db.upsert_chat_metadata.assert_awaited_once_with(jid="a@g.us", tags=["keep", "new"])


async def test_update_tags_changes_nothing_if_any_chat_is_hidden(mock_db: AsyncMock):
    mock_db.list_allowed_jids.return_value = {"a@g.us"}
    with pytest.raises(ToolError, match="allowlist"):
        await update_tags(jids=["a@g.us", "hidden@g.us"], add=["x"])
    mock_db.upsert_chat_metadata.assert_not_awaited()


# ── tag aliases (0045) ───────────────────────────────────────────────────────


def _alias_db(monkeypatch) -> AsyncMock:
    """The alias tools are per person, so they use the database, not a chat scope."""
    db = AsyncMock(spec=DatabaseManager)
    monkeypatch.setattr(state, "db", db)
    monkeypatch.setattr("botsapp.tools.caller_email", lambda: "me@example.com")
    return db


async def test_tag_alias_tools_act_for_the_caller(monkeypatch):
    mock_db = _alias_db(monkeypatch)
    mock_db.list_tag_aliases.return_value = [["BA", "Bnei Akiva"]]
    assert _dump(await add_tag_alias("Bnei Akiva", "BA")) == {"groups": [["BA", "Bnei Akiva"]]}
    mock_db.add_tag_alias.assert_awaited_once_with("me@example.com", "Bnei Akiva", "BA")
    await remove_tag_alias("BA")
    mock_db.remove_tag_alias.assert_awaited_once_with("me@example.com", "BA")
    await list_tag_aliases()
    mock_db.list_tag_aliases.assert_awaited_with("me@example.com")


async def test_add_tag_alias_says_why_a_name_is_refused(monkeypatch):
    mock_db = _alias_db(monkeypatch)
    mock_db.add_tag_alias.side_effect = ValueError("no commas")
    with pytest.raises(ToolError, match="no commas"):
        await add_tag_alias("a", "b,c")
