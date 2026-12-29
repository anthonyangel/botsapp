"""
Route tests for the admin UI (botsapp.admin.app). Bridge-agnostic:
bridge is mocked against bridge.Bridge, same as test_tools.py, so
these tests never assume a concrete client.

Bypasses the real lifespan's DB/bridge connections (no SQLite file or live
bridge needed to run these) by monkeypatching DatabaseManager.connect/
ensure_schema before the Starlette TestClient triggers startup, then
injecting mocks into botsapp.state / admin.app._raw_store directly —
the same pattern conftest.py uses for the MCP server's own tools.
"""

import asyncio
import dataclasses
import logging
from unittest.mock import AsyncMock

import pytest
from starlette.testclient import TestClient

import botsapp.admin.accounts as accounts_module
import botsapp.admin.app as admin_app
import botsapp.admin.auth as admin_auth
import botsapp.state as state
from botsapp.admin import avatars
from botsapp.bridge import ContactInfo, GroupInfo, LabelInfo, PairingError, SessionStatus
from botsapp.db import DatabaseManager

_LOGGED_IN_STATUS = SessionStatus(
    connected=True, logged_in=True, jid="972@s.whatsapp.net", name="Family Phone"
)


@pytest.fixture
def client(monkeypatch):
    async def fake_connect(self):
        self._conn = object()
        return self._conn

    async def fake_ensure_schema(self):
        pass

    monkeypatch.setattr(DatabaseManager, "connect", fake_connect)
    monkeypatch.setattr(DatabaseManager, "ensure_schema", fake_ensure_schema)
    monkeypatch.setattr(DatabaseManager, "close", AsyncMock())
    monkeypatch.setenv("DATABASE_URL", "fake.db")
    monkeypatch.setenv("WAHA_URL", "http://fake")
    monkeypatch.setenv("WAHA_API_KEY", "fake-key")

    dev_config = admin_auth.AdminAuthConfig(
        client=None, secret=b"", base_url="", dev_user="admin@example.com"
    )
    monkeypatch.setattr(admin_auth, "config_from_env", lambda: dev_config)

    with TestClient(admin_app.app) as c:
        # Replace the real bridge the lifespan built with a mock, and give
        # the module its own fake unfiltered store — same idea as
        # conftest.py's _patch_state, scoped to this app instead.
        bridge = AsyncMock()
        bridge.get_session_status.return_value = _LOGGED_IN_STATUS
        bridge.get_contacts.return_value = []
        bridge.list_groups.return_value = []
        bridge.get_avatar_url.return_value = None
        # Sign in as an admin who owns the default account (auth is covered
        # in test_admin_auth.py); chat_db stands in for the per-viewer handle.
        state.db.get_user = AsyncMock(return_value={"email": "admin@example.com", "is_admin": True})
        primary = {
            "id": "default",
            "label": "Primary",
            "owner_email": "admin@example.com",
            "waha_key_id": None,
            "waha_key_actions": None,
        }
        state.db.list_accounts_for_user = AsyncMock(return_value=[primary])
        state.db.list_accounts = AsyncMock(return_value=[primary])
        state.db.list_users = AsyncMock(return_value=[{"email": "admin@example.com"}])
        state.db.get_account = AsyncMock(return_value=primary)
        state.db.list_grants = AsyncMock(return_value=[])
        state.db.list_tag_aliases = AsyncMock(return_value=[])

        async def _bridge(_request):
            return bridge

        monkeypatch.setattr(admin_app, "_bridge", _bridge)
        assert state.registry is not None
        state.registry.for_account = AsyncMock(return_value=bridge)
        chat_db = AsyncMock()
        chat_db.get_chat_metadata.return_value = None
        monkeypatch.setattr(admin_app, "_chat_db", lambda _request, _viewer=None: chat_db)
        c.chat_db = chat_db
        # Module-level, populated fresh by each /chats GET (see its own
        # docstring) — reset between tests so one test's community jid
        # can't leak into the next's redirect-tab lookup.
        admin_app._community_jids.clear()
        avatars.clear()
        bridge.get_chats.return_value = []
        c.bridge = bridge
        yield c


def test_session_page_shows_qr_when_not_logged_in(client):
    client.bridge.get_session_status.return_value = SessionStatus(
        connected=True, logged_in=False, qr_code="data:image/png;base64,AAAA"
    )
    r = client.get("/")
    assert r.status_code == 200
    assert "Waiting for QR scan" in r.text


def test_session_page_shows_connected(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Family Phone" in r.text


def test_session_page_shows_active_bridge(client):
    r = client.get("/")
    assert "WAHA" in r.text


def test_session_page_shows_connect_button_when_never_attempted(client):
    client.bridge.get_session_status.return_value = SessionStatus(connected=False, logged_in=False)
    r = client.get("/")
    assert r.status_code == 200
    assert "Connect WhatsApp" in r.text


def test_loading_session_page_never_triggers_connect(client):
    # Regression test: GET / used to call connect_or_get_status, which
    # re-issued a fresh QR (and killed the bridge's channel for whatever QR
    # was already mid-scan) on every single page load/refresh — the actual
    # cause of "QR linking isn't working". / must only ever poll status.
    client.bridge.get_session_status.return_value = SessionStatus(
        connected=True, logged_in=False, qr_code="data:image/png;base64,AAAA"
    )
    client.get("/")
    client.get("/")
    client.get("/")
    client.bridge.connect.assert_not_awaited()


def test_session_status_json_reflects_current_state(client):
    client.bridge.get_session_status.return_value = SessionStatus(
        connected=True, logged_in=False, qr_code="data:image/png;base64,AAAA"
    )
    r = client.get("/accounts/default/session/status.json")
    assert r.status_code == 200
    body = r.json()
    assert body["logged_in"] is False
    assert body["qr_code"] == "data:image/png;base64,AAAA"
    client.bridge.connect.assert_not_awaited()


def test_session_status_json_reports_unreachable_bridge_as_error(client):
    # A well-behaved Bridge.get_session_status() never raises (see
    # WAHAClient) — it's already captured in .errors.
    client.bridge.get_session_status.return_value = SessionStatus(
        errors=["Cannot reach the bridge: no route to host"]
    )
    r = client.get("/accounts/default/session/status.json")
    assert r.status_code == 200
    assert "no route to host" in r.json()["errors"][0]


def test_connect_button_triggers_the_actual_connect_attempt(client):
    client.bridge.get_session_status.return_value = SessionStatus(connected=False, logged_in=False)
    client.bridge.connect.return_value = SessionStatus(connected=True, logged_in=False, qr_code="x")
    r = client.post("/accounts/default/session/connect", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    client.bridge.connect.assert_awaited_once()


def test_chats_page_shows_not_connected_state_when_logged_out(client):
    client.bridge.get_session_status.return_value = SessionStatus(connected=False, logged_in=False)
    r = client.get("/chats")
    assert r.status_code == 200
    assert "isn't connected" in r.text
    # Shouldn't even try to enrich chat/group data if there's nothing to show.
    client.bridge.get_contacts.assert_not_awaited()
    client.bridge.list_groups.assert_not_awaited()


def test_chats_page_lists_direct_chats_with_contact_name_and_metadata(client):
    client.bridge.get_chats.return_value = [
        {"jid": "155@s.whatsapp.net", "name": "155"},
    ]
    client.bridge.get_contacts.return_value = [
        ContactInfo(jid="155@s.whatsapp.net", name="Bob Smith", phone_number="155"),
    ]
    client.chat_db.get_chat_metadata.return_value = {"is_allowed": True, "tags": ["family"]}
    r = client.get("/chats")
    assert r.status_code == 200
    assert "Bob Smith" in r.text
    assert "family" in r.text


def test_chats_page_lists_groups_from_live_bridge_list_even_without_history(client):
    # No message history for this group at all — still must appear, since
    # you should be able to allow a group before it's ever posted anything.
    client.bridge.get_chats.return_value = []
    client.bridge.list_groups.return_value = [
        GroupInfo(
            jid="g1@g.us",
            name="Family Group",
            topic="Just us",
            participant_count=2,
            participants=["a@s.whatsapp.net", "b@s.whatsapp.net"],
            is_community=False,
        ),
    ]
    r = client.get("/chats")
    assert r.status_code == 200
    assert "Family Group" in r.text
    assert "2 members" in r.text
    assert "Just us" in r.text


def test_chats_page_splits_communities_into_their_own_tab(client):
    # A WhatsApp Community is structurally a group (jid also ends "@g.us")
    # but its own participant count is meaningless (just its admins, not
    # real membership — see _community_row's docstring) — it gets its own
    # tab, not a badge bolted onto the Groups table.
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="g1@g.us", name="Community HQ", is_community=True, participant_count=1),
        GroupInfo(jid="g2@g.us", name="Regular Group", is_community=False, participant_count=5),
    ]
    r = client.get("/chats")
    assert r.status_code == 200
    assert 'panel="community-panel"' in r.text
    assert ">Communities<" in r.text

    community_start = r.text.index('name="community-panel"')
    community_end = r.text.index('name="newsletter-panel"')
    community_section = r.text[community_start:community_end]
    assert "Community HQ" in community_section
    assert "Regular Group" not in community_section
    assert ">Members<" not in community_section  # no member-count column at all

    groups_section = r.text[r.text.index('name="groups-panel"') : community_start]
    assert "Regular Group" in groups_section
    assert "5 members" in groups_section
    assert "Community HQ" not in groups_section


def test_chats_page_shows_groups_loaded_gap(client):
    # Regression test for the diagnosed live gap: WAHA's NOWEB engine can
    # know about far more group *chats* (every real group jid ends
    # "@g.us") than it has full group metadata for. Surface the gap
    # instead of silently under-showing.
    client.bridge.get_chats.return_value = [
        {"jid": "g1@g.us", "name": "g1"},
        {"jid": "g2@g.us", "name": "g2"},  # no metadata from list_groups()
    ]
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="g1@g.us", name="Group One"),
    ]
    r = client.get("/chats")
    assert "Loaded 1/2 groups" in r.text


def test_groups_tab_is_ordered_by_chat_activity_not_list_groups_order(client):
    # list_groups() itself carries no order; the chats list (get_chats)
    # does, newest-activity first — reuse that ordering for the groups tab
    # instead of whatever list_groups() happened to return them in.
    client.bridge.get_chats.return_value = [
        {"jid": "newest@g.us", "name": "newest"},
        {"jid": "middle@g.us", "name": "middle"},
        {"jid": "oldest@g.us", "name": "oldest"},
    ]
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="oldest@g.us", name="Oldest Group"),
        GroupInfo(jid="newest@g.us", name="Newest Group"),
        GroupInfo(jid="middle@g.us", name="Middle Group"),
    ]
    r = client.get("/chats")
    positions = [r.text.index(n) for n in ("Newest Group", "Middle Group", "Oldest Group")]
    assert positions == sorted(positions)


def test_groups_with_no_chat_history_sort_after_active_ones(client):
    client.bridge.get_chats.return_value = [
        {"jid": "active@g.us", "name": "active"},
    ]
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="never-messaged@g.us", name="Quiet Group"),
        GroupInfo(jid="active@g.us", name="Active Group"),
    ]
    r = client.get("/chats")
    assert r.text.index("Active Group") < r.text.index("Quiet Group")


def test_chats_page_hides_groups_loaded_note_once_caught_up(client):
    client.bridge.get_chats.return_value = [
        {"jid": "g1@g.us", "name": "g1"},
    ]
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="g1@g.us", name="Group One"),
    ]
    r = client.get("/chats")
    assert "groups loaded" not in r.text.lower()


def test_chats_page_hides_status_tab_when_never_seen(client):
    # Some bridges (WAHA, confirmed live) never surface a status@broadcast
    # chat at all — nothing to toggle, so the tab is omitted entirely
    # rather than showing a dead "nothing here" panel.
    r = client.get("/chats")
    assert 'panel="status-panel"' not in r.text
    assert ">Status<" not in r.text


def test_chats_page_shows_status_tab_when_seen(client):
    client.bridge.get_chats.return_value = [{"jid": "status@broadcast", "name": ""}]
    r = client.get("/chats")
    assert "Status/Stories" in r.text
    assert ">Status<" in r.text


def test_chats_page_separates_newsletters_into_their_own_tab(client):
    # @newsletter (WhatsApp Channels) jids must not be lumped into the
    # direct-chats tab — they get their own, alongside Chats/Groups.
    client.bridge.get_chats.return_value = [
        {"jid": "123@newsletter", "name": "Tech News"},
        {"jid": "155@s.whatsapp.net", "name": "155"},
    ]
    r = client.get("/chats")
    assert r.status_code == 200
    assert "Tech News" in r.text
    assert 'panel="newsletter-panel"' in r.text
    assert ">Newsletters<" in r.text


def test_chats_page_shows_country_flag_for_direct_chat(client):
    client.bridge.get_chats.return_value = [
        {"jid": "972501234567@s.whatsapp.net", "name": "972501234567"},
    ]
    r = client.get("/chats")
    assert "🇮🇱" in r.text
    assert "+972" in r.text


def test_chats_page_omits_country_flag_for_unresolvable_jid(client):
    # An @lid contact never resolved to a phone jid — no crash, just no flag.
    client.bridge.get_chats.return_value = [
        {"jid": "12345@lid", "name": "Mystery"},
    ]
    r = client.get("/chats")
    assert r.status_code == 200
    assert "Mystery" in r.text


def test_chats_page_shows_placeholder_when_empty(client):
    r = client.get("/chats")
    assert r.status_code == 200
    assert "No direct chats yet" in r.text
    assert "any groups yet" in r.text


def test_chats_page_shows_active_bridge(client):
    r = client.get("/chats")
    assert "WAHA" in r.text


def test_toggle_allowed_on(client):
    r = client.post("/chats/g1@g.us/allow", data={"is_allowed": "on"}, follow_redirects=False)
    assert r.status_code == 303
    # Regression: redirect must land back on the tab the jid actually
    # belongs to (a group here) — not always Chats, or ticking a checkbox
    # on the Groups tab flips the page back to Chats underneath the user.
    assert r.headers["location"] == "/chats#groups-panel"
    client.chat_db.set_chat_allowed.assert_awaited_once_with(jid="g1@g.us", is_allowed=True)


def test_toggle_allowed_redirects_to_chats_tab_for_direct_chat(client):
    r = client.post(
        "/chats/155@s.whatsapp.net/allow", data={"is_allowed": "on"}, follow_redirects=False
    )
    assert r.headers["location"] == "/chats#direct-panel"


def test_toggle_allowed_redirects_to_community_tab(client):
    # _classify() can't tell a community from an ordinary group on jid
    # alone (both end "@g.us") — a prior /chats load must have populated
    # _community_jids for this redirect to land on the right tab.
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="g1@g.us", name="Community HQ", is_community=True),
    ]
    client.get("/chats")
    r = client.post("/chats/g1@g.us/allow", data={"is_allowed": "on"}, follow_redirects=False)
    assert r.headers["location"] == "/chats#community-panel"


def test_toggle_allowed_redirects_to_status_tab(client):
    r = client.post(
        "/chats/status@broadcast/allow", data={"is_allowed": "on"}, follow_redirects=False
    )
    assert r.headers["location"] == "/chats#status-panel"


def test_toggle_allowed_off_when_unchecked(client):
    # An unchecked checkbox simply isn't submitted — no "is_allowed" key at all.
    client.post("/chats/g1@g.us/allow", data={}, follow_redirects=False)
    client.chat_db.set_chat_allowed.assert_awaited_once_with(jid="g1@g.us", is_allowed=False)


def test_save_metadata_parses_comma_separated_tags(client):
    r = client.post(
        "/chats/g1@g.us/metadata",
        data={"tags": " family , core "},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/chats#groups-panel"
    client.chat_db.upsert_chat_metadata.assert_awaited_once_with(
        jid="g1@g.us", tags=["family", "core"]
    )


def test_save_metadata_empty_tags(client):
    client.post("/chats/g1@g.us/metadata", data={"tags": ""}, follow_redirects=False)
    client.chat_db.upsert_chat_metadata.assert_awaited_once_with(jid="g1@g.us", tags=[])


def _labelled(client):
    client.bridge.list_labels.return_value = [
        LabelInfo(id="2", name="Favourites"),
        LabelInfo(id="8", name="Estate Agents", color="#99b6c1"),
        LabelInfo(id="9", name="Kids"),
    ]
    members = {"2": ["155@s.whatsapp.net"], "8": ["155@s.whatsapp.net"], "9": []}
    client.bridge.get_label_chat_jids.side_effect = lambda label_id: members[label_id]
    client.bridge.get_chats.return_value = [{"jid": "155@s.whatsapp.net", "name": "Bob"}]


def test_chats_page_shows_labels_apart_from_tags_and_hides_builtins(client):
    _labelled(client)
    client.chat_db.get_chat_metadata.return_value = {"is_allowed": True, "tags": ["family"]}
    r = client.get("/chats")
    assert 'class="label-pill"' in r.text
    assert "Estate Agents" in r.text
    assert "Favourites" not in r.text  # built-in filter, not a list
    assert 'value="9"' in r.text  # unassigned label is offered in the picker
    assert 'value="2"' not in r.text


def test_owner_sets_labels_keeping_builtin_memberships(client):
    _labelled(client)
    r = client.post(
        "/chats/155@s.whatsapp.net/labels",
        data={"label": ["9", "8", "999"]},
        follow_redirects=False,
    )
    assert r.status_code == 303
    client.bridge.set_chat_labels.assert_awaited_once_with("155@s.whatsapp.net", ["2", "8", "9"])


def test_owner_creates_a_label(client):
    r = client.post("/labels/create", data={"name": " Work "}, follow_redirects=False)
    assert r.status_code == 303
    client.bridge.create_label.assert_awaited_once_with("Work")
    assert client.post("/labels/create", data={"name": " "}).status_code == 400


def test_label_errors_do_not_break_the_chats_page(client):
    client.bridge.list_labels.side_effect = RuntimeError("boom")
    client.bridge.get_chats.return_value = [{"jid": "155@s.whatsapp.net", "name": "Bob"}]
    assert client.get("/chats").status_code == 200


# ── recovering a failed session, phone-number pairing, audit log ─────────────


def test_failed_session_offers_connect_force_repair_and_phone_linking(client):
    # A FAILED session (e.g. WhatsApp rejected its saved login) used to fall
    # into the "Can't reach the bridge" panel when WAHA attached an error, or
    # the plain "Not connected" one otherwise — neither offered Force re-pair,
    # the only way out of a login WhatsApp will 401 on every reconnect.
    client.bridge.get_session_status.return_value = SessionStatus(
        connected=False, failed=True, errors=["Connection Failure"]
    )
    page = client.get("/").text
    assert "Connection failed" in page
    assert "Can't reach the bridge" not in page
    assert "Connection Failure" in page
    assert 'action="/accounts/default/session/connect"' in page
    assert 'action="/accounts/default/session/reset"' in page
    assert 'action="/accounts/default/session/pairing-code"' in page


def test_unreachable_bridge_still_reads_as_unreachable(client):
    client.bridge.get_session_status.return_value = SessionStatus(errors=["Cannot reach WAHA"])
    page = client.get("/").text
    assert "Can't reach the bridge" in page
    assert "session/reset" not in page


@pytest.mark.parametrize(
    "status",
    [
        SessionStatus(connected=False, logged_in=False),
        SessionStatus(connected=True, logged_in=False, qr_code="data:image/png;base64,AAAA"),
    ],
    ids=["not-connected", "waiting-for-qr"],
)
def test_phone_linking_is_offered_whenever_not_yet_linked(client, status):
    client.bridge.get_session_status.return_value = status
    page = client.get("/").text
    assert "Link with phone number instead" in page
    assert "session/reset" not in page  # nothing saved to clear yet


def test_connected_session_has_no_phone_linking_form(client):
    page = client.get("/").text
    assert "session/reset" in page and "session/disconnect" in page
    assert "session/pairing-code" not in page


def test_connect_retries_a_failed_session_even_with_an_error_attached(client):
    client.bridge.get_session_status.return_value = SessionStatus(
        connected=False, failed=True, errors=["Connection Failure"]
    )
    client.bridge.connect.return_value = SessionStatus(connected=True, qr_code="x")
    client.post("/accounts/default/session/connect", follow_redirects=False)
    client.bridge.connect.assert_awaited_once()


def test_connect_does_not_retry_when_the_bridge_is_unreachable(client):
    client.bridge.get_session_status.return_value = SessionStatus(errors=["Cannot reach WAHA"])
    client.post("/accounts/default/session/connect", follow_redirects=False)
    client.bridge.connect.assert_not_awaited()


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("+972 58-123 4567", "972581234567"),
        ("00972581234567", "972581234567"),
        ("972 (58) 123 4567", "972581234567"),
        ("+44 7911 123456", "447911123456"),
    ],
)
def test_pairing_code_shows_the_code_for_a_normalised_number(client, typed, sent):
    client.bridge.request_pairing_code.return_value = "ABCD-1234"
    r = client.post(
        "/accounts/default/session/pairing-code", data={"phone": typed}, follow_redirects=False
    )
    assert r.status_code == 303
    client.bridge.request_pairing_code.assert_awaited_once_with(sent)
    # The access log records full URLs: neither the code nor the number may be in it.
    location = r.headers["location"]
    assert "ABCD-1234" not in location and sent not in location and sent[-4:] not in location
    page = client.get(location).text
    assert "ABCD-1234" in page and f"ending {sent[-4:]}" in page
    assert sent not in page  # only the last digits are echoed back


def test_pairing_code_notice_is_only_for_its_requester_and_expires(client, monkeypatch):
    client.bridge.request_pairing_code.return_value = "ABCD-1234"
    location = client.post(
        "/accounts/default/session/pairing-code",
        data={"phone": "+972581234567"},
        follow_redirects=False,
    ).headers["location"]
    assert "ABCD-1234" in client.get(location).text
    assert "ABCD-1234" in client.get(location).text  # survives the QR card's own reload

    other = {"email": "other@example.com", "is_admin": True}
    assert admin_auth.config is not None
    with monkeypatch.context() as m:
        m.setattr(
            admin_auth, "config", dataclasses.replace(admin_auth.config, dev_user=other["email"])
        )
        m.setattr(state.db, "get_user", AsyncMock(return_value=other))
        assert "ABCD-1234" not in client.get(location).text

    monkeypatch.setattr(accounts_module.time, "monotonic", lambda: float("inf"))
    assert "ABCD-1234" not in client.get(location).text


@pytest.mark.parametrize("typed", ["", "058 123 4567", "12345", "not a number"])
def test_pairing_code_refuses_a_number_without_a_country_code(client, typed):
    r = client.post(
        "/accounts/default/session/pairing-code", data={"phone": typed}, follow_redirects=False
    )
    assert "error=" in r.headers["location"]
    client.bridge.request_pairing_code.assert_not_awaited()


def test_pairing_code_failure_is_shown_as_is(client):
    client.bridge.request_pairing_code.side_effect = PairingError("Use Force re-pair first.")
    r = client.post(
        "/accounts/default/session/pairing-code",
        data={"phone": "+972581234567"},
        follow_redirects=False,
    )
    assert "Use Force re-pair first." in client.get(r.headers["location"]).text


def test_pairing_actions_are_audit_logged_with_who_did_them(client, caplog):
    caplog.set_level(logging.INFO, logger="botsapp.admin.accounts")
    client.bridge.request_pairing_code.return_value = "ABCD-1234"
    client.post("/accounts/default/session/reset", follow_redirects=False)
    client.post(
        "/accounts/default/session/pairing-code",
        data={"phone": "+972581234567"},
        follow_redirects=False,
    )
    lines = [r.getMessage() for r in caplog.records]
    assert "admin force re-pair on account default by admin@example.com" in lines
    assert any(
        line.startswith("admin pairing code on account default by admin@example.com")
        and "4567" in line
        and "972581234567" not in line  # only the last digits, not the whole number
        for line in lines
    )


def test_force_repair_reports_a_failed_delete(client):
    client.bridge.delete_session.side_effect = RuntimeError("WAHA DELETE → 500")
    r = client.post("/accounts/default/session/reset", follow_redirects=False)
    assert "error=" in r.headers["location"]


@pytest.mark.parametrize(
    ("name", "email", "expected"),
    [
        ("Ada Lovelace", "a@x.com", "AL"),
        ("Ada King Lovelace", "a@x.com", "AL"),
        ("Ada", "a@x.com", "A"),
        ("", "zed@x.com", "Z"),
        ("", "", ""),
    ],
)
def test_initials(name, email, expected):
    from botsapp.admin.templates import initials

    assert initials(name, email) == expected


# ── Digest page (docs/decisions/0041) ────────────────────────────────────────


def test_digest_page_lists_allowed_groups_and_escapes_names(client):
    client.chat_db.list_allowed_jids.return_value = {"g1@g.us"}
    client.chat_db.get_chat_metadata.return_value = {"tags": ["Digest"]}
    client.bridge.list_groups.return_value = [
        GroupInfo(jid="g1@g.us", name="School <b>"),
        GroupInfo(jid="g2@g.us", name="Not shared"),
    ]
    r = client.get("/digest")
    assert r.status_code == 200
    assert 'name="group" value="g1@g.us" checked' in r.text
    assert "School &lt;b&gt;" in r.text
    assert "Not shared" not in r.text
    assert "<textarea" not in r.text
    assert "Set up my WhatsApp digest" in r.text
    assert "Run my WhatsApp digest" in r.text


def test_digest_page_works_while_whatsapp_is_down(client):
    client.chat_db.list_allowed_jids.return_value = set()
    client.bridge.list_groups.side_effect = RuntimeError("down")
    r = client.get("/digest")
    assert r.status_code == 200
    assert "Couldn&#x27;t load your groups" in r.text


def test_saving_the_digest_changes_only_listed_allowed_groups(client):
    tags = {"on@g.us": ["a"], "off@g.us": ["digest", "b"], "kept@g.us": ["digest"]}
    client.chat_db.list_allowed_jids.return_value = {*tags}
    client.chat_db.get_chat_metadata.side_effect = lambda jid: {"tags": tags[jid]}
    r = client.post(
        "/digest",
        data={
            "shown": ["on@g.us", "off@g.us", "forged@g.us"],
            "group": ["on@g.us", "forged@g.us"],
        },
        headers={"origin": "http://testserver"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    saved = {
        c.kwargs["jid"]: c.kwargs["tags"]
        for c in client.chat_db.upsert_chat_metadata.await_args_list
    }
    assert saved == {"on@g.us": ["a", "digest"], "off@g.us": ["b"]}


# ── profile pictures ─────────────────────────────────────────────────────────

_ALICE = "111@s.whatsapp.net"


def test_chats_page_renders_without_waiting_for_pictures(client):
    client.bridge.get_chats.return_value = [{"jid": _ALICE, "name": "Alice"}]
    r = client.get("/chats")
    assert f'data-avatar-jid="{_ALICE}"' in r.text
    client.bridge.get_avatar_url.assert_not_awaited()


def test_avatars_are_fetched_once_and_then_rendered_inline(client):
    client.bridge.get_chats.return_value = [{"jid": _ALICE, "name": "Alice"}]
    client.bridge.get_avatar_url.return_value = "https://pps.example/alice.jpg"
    for _ in range(2):
        r = client.post("/chats/avatars.json", json={"jids": [_ALICE]})
        assert r.json() == {_ALICE: "https://pps.example/alice.jpg"}
    client.bridge.get_avatar_url.assert_awaited_once_with(_ALICE)

    page = client.get("/chats").text
    assert 'image="https://pps.example/alice.jpg"' in page
    assert f'data-avatar-jid="{_ALICE}"' not in page


def test_slow_picture_lookup_is_given_up_on(client, monkeypatch):
    async def hang(_jid):
        await asyncio.sleep(30)

    monkeypatch.setattr(avatars, "_TIMEOUT_SECONDS", 0.01)
    client.bridge.get_avatar_url.side_effect = hang
    r = client.post("/chats/avatars.json", json={"jids": [_ALICE]})
    assert r.status_code == 200
    assert r.json() == {}


@pytest.mark.parametrize(
    "body", [[], {}, {"jids": "x"}, {"jids": [1]}, {"jids": ["a"] * (avatars.BATCH_LIMIT + 1)}]
)
def test_avatars_rejects_bad_requests(client, body):
    assert client.post("/chats/avatars.json", json=body).status_code == 400
    client.bridge.get_avatar_url.assert_not_awaited()
