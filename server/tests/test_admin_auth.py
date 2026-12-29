"""AuthKit login for the admin UI (docs/decisions/0026), against a stubbed
WorkOS client — no network. Policy per route is in admin/auth.py's docstring."""

import time
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient
from stub_authkit import StubAuthKit
from workos import TransportError, WorkOSError

import botsapp.admin.app as admin_app
import botsapp.admin.auth as auth
import botsapp.state as state
from botsapp.db import DatabaseManager

SECRET = b"s" * 32
BASE = "https://admin.example.test"
ADMIN, OWNER, GUEST, STRANGER = (
    "admin@example.com",
    "owner@example.com",
    "guest@example.com",
    "stranger@example.com",
)


@pytest.fixture
def stub() -> StubAuthKit:
    s = StubAuthKit()
    s.users = {
        "admin": auth.AuthUser(ADMIN, True, "org_1"),
        "owner": auth.AuthUser(OWNER, True, "org_1"),
        "guest": auth.AuthUser(GUEST, True, "org_1"),
        "stranger": auth.AuthUser(STRANGER, True, "org_1"),
        "unverified": auth.AuthUser(OWNER, False, "org_1"),
        "otherorg": auth.AuthUser(OWNER, True, "org_other"),
    }
    return s


@pytest.fixture
def client(monkeypatch, stub):
    async def fake_connect(self):
        self._conn = object()
        return self._conn

    monkeypatch.setattr(DatabaseManager, "connect", fake_connect)
    monkeypatch.setattr(DatabaseManager, "ensure_schema", AsyncMock())
    monkeypatch.setattr(DatabaseManager, "close", AsyncMock())
    monkeypatch.setenv("DATABASE_URL", "fake.db")
    monkeypatch.setenv("WAHA_URL", "http://fake")
    monkeypatch.setenv("WAHA_API_KEY", "fake-key")
    cfg = auth.AdminAuthConfig(client=stub, secret=SECRET, base_url=BASE, organization_id="org_1")
    monkeypatch.setattr(auth, "config_from_env", lambda: cfg)

    users = {
        ADMIN: {"email": ADMIN, "is_admin": True},
        OWNER: {"email": OWNER, "is_admin": False},
        GUEST: {"email": GUEST, "is_admin": False},
    }
    holders = {ADMIN, OWNER, GUEST}  # STRANGER has no user row

    with TestClient(admin_app.app, base_url=BASE, follow_redirects=False) as c:
        bridge = AsyncMock()
        bridge.get_session_status.return_value = AsyncMock()
        bridge.list_groups.return_value = []
        bridge.get_contacts.return_value = []
        bridge.get_avatar_url.return_value = None
        bridge.get_chats.return_value = []
        state.db.get_user = AsyncMock(side_effect=lambda e: users.get(e))
        primary = {"id": "default", "label": "Primary", "owner_email": OWNER}
        state.db.list_accounts = AsyncMock(return_value=[primary])
        state.db.get_account = AsyncMock(return_value=primary)
        state.db.list_grants = AsyncMock(return_value=[GUEST])
        state.db.list_tag_aliases = AsyncMock(return_value=[])
        state.db.list_allowed_jids_for = AsyncMock(return_value=set())
        state.db.get_chat_access = AsyncMock(return_value=None)
        state.db.list_accounts_for_user = AsyncMock(
            side_effect=lambda e: [primary] if e in holders else []
        )

        assert state.registry is not None
        state.registry.for_account = AsyncMock(return_value=bridge)

        async def _bridge(_request):
            return bridge

        monkeypatch.setattr(admin_app, "_bridge", _bridge)
        state.db.list_users = AsyncMock(return_value=[])
        state.db.add_user = AsyncMock()
        state.db.remove_user = AsyncMock()
        c.cfg = cfg
        c.bridge = bridge
        yield c


def _sign_in(client: TestClient, email: str, kind: str = "live") -> None:
    client.cookies.set(auth.SESSION_COOKIE, f"{kind}:{email}")


def _same_origin() -> dict[str, str]:
    return {"origin": BASE}


# ── unauthenticated ──────────────────────────────────────────────────────────


def test_unauthenticated_get_redirects_to_login_with_next(client):
    r = client.get("/chats")
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Fchats"


def test_unauthenticated_post_is_401(client):
    assert client.post("/session/connect", headers=_same_origin()).status_code == 401


def test_unreadable_session_is_signed_out_and_cleared(client):
    _sign_in(client, ADMIN, kind="garbage")
    r = client.get("/chats")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert "max-age=0" in r.headers["set-cookie"].lower()


def test_expired_access_token_is_refreshed_and_written_back(client):
    _sign_in(client, OWNER, kind="expired")
    r = client.get("/chats")
    assert r.status_code == 200
    # (The test client keeps hand-set and server-set cookies apart, so check
    # what was sent rather than reading the jar.)
    assert f'{auth.SESSION_COOKIE}="live:{OWNER}"' in r.headers["set-cookie"]


def test_a_session_workos_has_ended_stops_working_at_the_next_refresh(client, stub):
    stub.ended.add(OWNER)
    _sign_in(client, OWNER, kind="expired")
    assert client.get("/chats").status_code == 303


def test_a_failing_session_check_signs_out_rather_than_crashing(client, stub, monkeypatch):
    monkeypatch.setattr(stub, "check_session", AsyncMock(side_effect=RuntimeError("jwks down")))
    _sign_in(client, OWNER)
    assert client.get("/chats").status_code == 303


# ── login flow ───────────────────────────────────────────────────────────────


def _begin_login(client: TestClient, next_path: str = "/chats") -> str:
    r = client.get("/login", params={"next": next_path})
    assert r.status_code == 303
    loc = urlparse(r.headers["location"])
    assert loc.netloc == "authkit.test"
    query = parse_qs(loc.query)
    assert query["redirect_uri"] == [f"{BASE}/auth/callback"]
    assert auth.STATE_COOKIE in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"]
    return query["state"][0]


def test_full_login_sets_session_and_returns_to_next(client):
    nonce = _begin_login(client)
    r = client.get("/auth/callback", params={"code": "owner", "state": nonce})
    assert r.status_code == 303
    assert r.headers["location"] == "/chats"
    cookies = r.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith(auth.SESSION_COOKIE))
    assert "HttpOnly" in session and "SameSite=lax" in session and "Secure" in session
    # The cookie holds the sealed session; it works on the next request.
    assert client.get("/chats").status_code == 200


def test_callback_with_wrong_state_is_refused(client):
    _begin_login(client)
    r = client.get("/auth/callback", params={"code": "owner", "state": "not-the-nonce"})
    assert r.status_code == 400
    assert auth.SESSION_COOKIE not in r.headers.get("set-cookie", "")


def test_callback_without_login_attempt_is_refused(client):
    assert client.get("/auth/callback", params={"code": "owner", "state": "x"}).status_code == 400


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("stranger", 403),  # signed up at AuthKit but never invited
        ("unverified", 403),
        ("otherorg", 403),
        ("garbage", 502),  # provider refused the code
    ],
)
def test_callback_refusals_issue_no_session(client, code, expected):
    nonce = _begin_login(client)
    r = client.get("/auth/callback", params={"code": code, "state": nonce})
    assert r.status_code == expected
    assert auth.SESSION_COOKIE not in r.headers.get("set-cookie", "")


@pytest.mark.parametrize("bad", ["//evil.example", "https://evil.example", "/\\evil.example", ""])
def test_next_cannot_redirect_off_site(client, bad):
    nonce = _begin_login(client, next_path=bad)
    r = client.get("/auth/callback", params={"code": "owner", "state": nonce})
    assert r.headers["location"] == "/"


def test_denial_page_escapes_the_email(client, stub):
    stub.users["xss"] = auth.AuthUser("<script>alert(1)</script>@x.test", True, "org_1")
    nonce = _begin_login(client)
    r = client.get("/auth/callback", params={"code": "xss", "state": nonce})
    assert r.status_code == 403
    assert "<script>alert" not in r.text


def test_logout_ends_the_workos_session_and_clears_the_cookie(client):
    _sign_in(client, OWNER)
    r = client.post("/logout", headers=_same_origin())
    assert r.status_code == 303
    loc = urlparse(r.headers["location"])
    assert loc.netloc == "authkit.test" and loc.path == "/logout"
    query = parse_qs(loc.query)
    assert query["session_id"] == [f"sid-{OWNER}"]
    assert query["return_to"] == [f"{BASE}/signed-out"]
    assert "max-age=0" in r.headers["set-cookie"].lower()


def test_logout_without_a_readable_session_still_lands_signed_out(client):
    _sign_in(client, OWNER, kind="garbage")
    r = client.post("/logout", headers=_same_origin())
    assert r.status_code == 303 and r.headers["location"] == "/signed-out"
    r = client.get("/signed-out")
    assert r.status_code == 200 and "Signed out" in r.text and "/login" in r.text


def test_logout_by_get_only_offers_the_button(client):
    _sign_in(client, OWNER)
    r = client.get("/logout")
    assert r.status_code == 200 and 'method="post"' in r.text
    assert "set-cookie" not in r.headers
    assert client.get("/chats").status_code == 200


def test_cross_site_logout_is_refused(client):
    _sign_in(client, OWNER)
    r = client.post("/logout", headers={"origin": "https://evil.test"})
    assert r.status_code == 403
    assert client.get("/chats").status_code == 200


# ── authorization per route ──────────────────────────────────────────────────


def test_signed_in_cookie_without_user_row_is_refused(client):
    _sign_in(client, STRANGER)
    assert client.get("/chats").status_code == 403


def test_access_page_is_admin_only(client):
    _sign_in(client, OWNER)
    assert client.get("/users").status_code == 403
    _sign_in(client, ADMIN)
    assert client.get("/users").status_code == 200


def test_session_pages_are_owner_or_admin_only(client):
    # Session actions go through the same _manageable() check as
    # grant/revoke/delete/key (0029) — a redirect with an "Unknown
    # account." flash either way, not a 403, so a non-owner can't tell a
    # real account they don't own from one that doesn't exist.
    _sign_in(client, GUEST)  # holds the account but doesn't own it
    r = client.post("/accounts/default/session/disconnect", headers=_same_origin())
    assert r.status_code == 303 and "error=Unknown" in r.headers["location"]
    r = client.post("/accounts/default/session/reset", headers=_same_origin())
    assert r.status_code == 303 and "error=Unknown" in r.headers["location"]
    _sign_in(client, OWNER)
    r = client.post("/accounts/default/session/disconnect", headers=_same_origin())
    assert r.status_code == 303 and "error=" not in r.headers["location"]
    _sign_in(client, ADMIN)
    r = client.post("/accounts/default/session/disconnect", headers=_same_origin())
    assert r.status_code == 303 and "error=" not in r.headers["location"]


def test_chat_pages_need_access_to_the_account(client):
    _sign_in(client, GUEST)
    assert client.get("/chats").status_code == 200
    state.db.list_accounts_for_user = AsyncMock(return_value=[])
    assert client.get("/chats").status_code == 403


def test_revoked_user_loses_access_on_the_next_request(client):
    _sign_in(client, GUEST)
    assert client.get("/chats").status_code == 200
    state.db.get_user = AsyncMock(return_value=None)  # removed after the cookie was issued
    assert client.get("/chats").status_code == 403


# ── CSRF ─────────────────────────────────────────────────────────────────────


def test_cross_site_post_is_refused(client):
    _sign_in(client, ADMIN)
    r = client.post(
        "/users/invite", data={"email": "x@example.com"}, headers={"origin": "https://evil.test"}
    )
    assert r.status_code == 403
    state.db.add_user.assert_not_awaited()


def test_post_without_origin_or_referer_is_refused(client):
    _sign_in(client, ADMIN)
    assert client.post("/users/invite", data={"email": "x@example.com"}).status_code == 403


def test_same_origin_post_is_accepted(client, monkeypatch):
    import botsapp.admin.users as users_module

    # The invite also makes an account (0031); this test is about the origin check only.
    monkeypatch.setattr(users_module, "free_account_id", AsyncMock(return_value="x"))
    monkeypatch.setattr(users_module, "create_account", AsyncMock(return_value=None))
    _sign_in(client, ADMIN)
    r = client.post("/users/invite", data={"email": "x@example.com"}, headers=_same_origin())
    assert r.status_code == 303
    state.db.add_user.assert_awaited_once_with("x@example.com", is_admin=False)


# ── config ───────────────────────────────────────────────────────────────────

_LOGIN_ENV = {
    "WORKOS_CLIENT_ID": "client_1",
    "WORKOS_API_KEY": "sk_test",
    "ADMIN_BASE_URL": "https://admin.example.test/",
    "BOTSAPP_SESSION_SECRET": "z" * 40,
}


def _clear(monkeypatch):
    for k in (
        *_LOGIN_ENV,
        "LOCAL_DEV_DISABLE_AUTH",
        "BOTSAPP_ADMIN_EMAIL",
        "WORKOS_ORG_ID",
    ):
        monkeypatch.delenv(k, raising=False)


def test_config_lists_everything_that_is_missing(monkeypatch):
    _clear(monkeypatch)
    with pytest.raises(RuntimeError, match="WORKOS_CLIENT_ID.*BOTSAPP_SESSION_SECRET"):
        auth.config_from_env()


def test_config_rejects_a_short_session_secret(monkeypatch):
    _clear(monkeypatch)
    for k, v in {**_LOGIN_ENV, "BOTSAPP_SESSION_SECRET": "short"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(RuntimeError, match="at least"):
        auth.config_from_env()


def test_config_builds_from_env(monkeypatch):
    _clear(monkeypatch)
    for k, v in _LOGIN_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("WORKOS_ORG_ID", "org_1")
    cfg = auth.config_from_env()
    assert cfg.base_url == "https://admin.example.test"
    assert cfg.redirect_uri == "https://admin.example.test/auth/callback"
    assert cfg.organization_id == "org_1" and cfg.secure_cookies and cfg.dev_user is None


def test_dev_mode_needs_an_identity_and_skips_login(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("LOCAL_DEV_DISABLE_AUTH", "1")
    with pytest.raises(RuntimeError, match="BOTSAPP_ADMIN_EMAIL"):
        auth.config_from_env()
    monkeypatch.setenv("BOTSAPP_ADMIN_EMAIL", "Dev@Example.com")
    assert auth.config_from_env().dev_user == "dev@example.com"


def test_unconfigured_login_fails_closed_without_an_explicit_opt_out(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("BOTSAPP_ADMIN_EMAIL", "me@example.com")  # not an opt-out by itself
    with pytest.raises(RuntimeError, match="not configured"):
        auth.config_from_env()


COOKIE_KEY = auth.session_cookie_key(SECRET)


def _sdk(org: str | None = "org_1"):
    from workos import AsyncWorkOSClient

    return AsyncWorkOSClient(api_key="sk_test", client_id="client_1"), org


def _workos(sdk, org) -> auth.WorkOSAuthKitClient:
    return auth.WorkOSAuthKitClient(sdk, org, cookie_password=COOKIE_KEY)


def _access_token(sid: str = "session_1") -> str:
    import jwt

    return jwt.encode({"sid": sid, "sub": "user_1"}, "k" * 32, algorithm="HS256")


def test_workos_authorization_url_shape():
    sdk, org = _sdk()
    url = _workos(sdk, org).authorization_url(
        redirect_uri="https://a.test/auth/callback", state="n"
    )
    query = parse_qs(urlparse(url).query)
    assert urlparse(url).netloc == "api.workos.com"
    assert query["client_id"] == ["client_1"] and query["provider"] == ["authkit"]
    assert query["organization_id"] == ["org_1"] and query["state"] == ["n"]
    assert query["redirect_uri"] == ["https://a.test/auth/callback"]


async def test_workos_exchange_code_maps_the_sdk_response(monkeypatch):
    from types import SimpleNamespace

    sdk, org = _sdk()
    from workos.session import unseal_data

    sdk, org = _sdk()
    response = SimpleNamespace(
        user=SimpleNamespace(
            id="user_1",
            email=" Mixed@Case.com ",
            email_verified=True,
            first_name="Ada",
            last_name="Lovelace",
            profile_picture_url="https://img.test/ada.png",
        ),
        organization_id="org_1",
        access_token=_access_token(),
        refresh_token="refresh_1",
    )
    exchange = AsyncMock(return_value=response)
    monkeypatch.setattr(sdk.user_management, "authenticate_with_code", exchange)
    user = await _workos(sdk, org).exchange_code("the-code")
    exchange.assert_awaited_once_with(code="the-code")
    assert (user.email, user.email_verified, user.organization_id) == (
        "mixed@case.com",
        True,
        "org_1",
    )
    sealed = unseal_data(user.sealed_session, COOKIE_KEY)
    assert sealed["refresh_token"] == "refresh_1"
    assert sealed["user"] == {
        "id": "user_1",
        "email": "mixed@case.com",
        "first_name": "Ada",
        "last_name": "Lovelace",
        "profile_picture_url": "https://img.test/ada.png",
    }


@pytest.mark.parametrize("error", [WorkOSError("nope"), TransportError("down")])
async def test_workos_exchange_failures_become_auth_errors(monkeypatch, error):
    sdk, org = _sdk()
    monkeypatch.setattr(sdk.user_management, "authenticate_with_code", AsyncMock(side_effect=error))
    with pytest.raises(auth.AuthError):
        await _workos(sdk, org).exchange_code("x")


def _sealed(access_token: str | None = None) -> str:
    from workos.session import seal_session_from_auth_response

    return seal_session_from_auth_response(
        access_token=access_token or _access_token(),
        refresh_token="refresh_1",
        user={"id": "user_1", "email": "Owner@Example.com"},
        cookie_password=COOKIE_KEY,
    )


def _fake_session(monkeypatch, sdk, authenticated, refreshed=None):
    from types import SimpleNamespace

    session = SimpleNamespace(
        authenticate=lambda: authenticated, refresh=AsyncMock(return_value=refreshed)
    )
    monkeypatch.setattr(sdk.user_management, "load_sealed_session", lambda **_: session)
    return session


async def test_workos_check_session_accepts_a_valid_access_token(monkeypatch):
    from types import SimpleNamespace

    sdk, org = _sdk()
    ok = SimpleNamespace(
        authenticated=True, user={"email": "Owner@Example.com"}, organization_id="org_1"
    )
    session = _fake_session(monkeypatch, sdk, ok)
    assert await _workos(sdk, org).check_session("x") == auth.SessionCheck("owner@example.com")
    session.refresh.assert_not_awaited()


async def test_workos_check_session_refreshes_an_expired_access_token(monkeypatch):
    from types import SimpleNamespace

    from workos.session import AuthenticateWithSessionCookieFailureReason as Reason

    sdk, org = _sdk()
    expired = SimpleNamespace(authenticated=False, reason=Reason.INVALID_JWT)
    fresh = SimpleNamespace(
        authenticated=True,
        user={"email": "owner@example.com", "email_verified": True},
        organization_id="org_1",
        sealed_session="new",
    )
    session = _fake_session(monkeypatch, sdk, expired, fresh)
    check = await _workos(sdk, org).check_session("x")
    assert check == auth.SessionCheck("owner@example.com", refreshed="new")
    session.refresh.assert_awaited_once_with(organization_id="org_1")


@pytest.mark.parametrize(
    ("user", "org_id"),
    [
        ({"email": "owner@example.com", "email_verified": True}, "org_other"),
        ({"email": "owner@example.com", "email_verified": True}, None),
        ({"email": "owner@example.com", "email_verified": False}, "org_1"),
    ],
)
async def test_workos_check_session_rechecks_org_and_verified_email(monkeypatch, user, org_id):
    from types import SimpleNamespace

    from workos.session import AuthenticateWithSessionCookieFailureReason as Reason

    sdk, org = _sdk()
    expired = SimpleNamespace(authenticated=False, reason=Reason.INVALID_JWT)
    fresh = SimpleNamespace(
        authenticated=True, user=user, organization_id=org_id, sealed_session="new"
    )
    _fake_session(monkeypatch, sdk, expired, fresh)
    assert await _workos(sdk, org).check_session("x") is None
    # The unrefreshed path applies the org check too.
    valid = SimpleNamespace(authenticated=True, user=user, organization_id=org_id)
    _fake_session(monkeypatch, sdk, valid)
    assert await _workos(sdk, org).check_session("x") is None


async def test_workos_check_session_fails_when_workos_refuses_the_refresh(monkeypatch):
    from types import SimpleNamespace

    from workos.session import AuthenticateWithSessionCookieFailureReason as Reason

    sdk, org = _sdk()
    expired = SimpleNamespace(authenticated=False, reason=Reason.INVALID_JWT)
    refused = SimpleNamespace(authenticated=False, reason=Reason.REFRESH_DENIED)
    _fake_session(monkeypatch, sdk, expired, refused)
    assert await _workos(sdk, org).check_session("x") is None


async def test_workos_check_session_rejects_an_unreadable_cookie_without_refreshing():
    sdk, org = _sdk()
    assert await _workos(sdk, org).check_session("not-a-sealed-session") is None


def test_workos_logout_url_carries_the_session_id_even_once_expired():
    sdk, org = _sdk()
    url = _workos(sdk, org).logout_url(_sealed(), return_to="https://a.test/signed-out")
    assert url is not None
    query = parse_qs(urlparse(url).query)
    assert urlparse(url).path.endswith("/user_management/sessions/logout")
    assert query["session_id"] == ["session_1"]
    assert query["return_to"] == ["https://a.test/signed-out"]


def test_workos_logout_url_is_none_for_an_unreadable_cookie():
    sdk, org = _sdk()
    assert _workos(sdk, org).logout_url("garbage", return_to="https://a.test/x") is None


def test_session_cookie_key_is_a_fernet_key_tied_to_the_secret():
    from cryptography.fernet import Fernet

    Fernet(auth.session_cookie_key(SECRET))  # raises if not a valid key
    assert auth.session_cookie_key(SECRET) != auth.session_cookie_key(b"t" * 32)


def test_a_cookie_for_one_purpose_is_not_valid_for_another():
    other = auth._sign(SECRET, {"e": ADMIN}, 60, "something-else")
    assert auth._unsign(SECRET, other) is None  # not accepted as a login state
    assert auth._unsign(SECRET, other, "something-else") is not None


def test_signed_payload_round_trip_and_expiry():
    token = auth._sign(SECRET, {"e": "a@b.c"}, 60)
    payload = auth._unsign(SECRET, token)
    assert payload is not None
    assert payload["e"] == "a@b.c"
    assert time.time() < payload["x"]
    assert auth._unsign(SECRET, auth._sign(SECRET, {"e": "a@b.c"}, -1)) is None
    assert auth._unsign(b"", token) is None
    assert auth._unsign(SECRET, token + "x") is None


async def test_workos_check_session_carries_name_and_photo(monkeypatch):
    from types import SimpleNamespace

    sdk, org = _sdk()
    ok = SimpleNamespace(
        authenticated=True,
        user={
            "email": "owner@example.com",
            "first_name": "Ada",
            "last_name": "Lovelace",
            "profile_picture_url": "https://img.test/ada.png",
        },
        organization_id="org_1",
    )
    _fake_session(monkeypatch, sdk, ok)
    check = await _workos(sdk, org).check_session("x")
    assert check == auth.SessionCheck(
        "owner@example.com", None, "Ada Lovelace", "https://img.test/ada.png"
    )


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ({}, ("", "")),
        ({"first_name": "Ada", "last_name": None}, ("Ada", "")),
        ({"name": "Ada L"}, ("Ada L", "")),
        # Only https photos: anything else could be a javascript:/http: URL.
        ({"profile_picture_url": "http://img.test/a.png"}, ("", "")),
        ({"profile_picture_url": "javascript:alert(1)"}, ("", "")),
    ],
)
def test_profile_of(user, expected):
    assert auth._profile_of(user) == expected


# ── avatar menu and /me ──────────────────────────────────────────────────────


def test_header_has_an_avatar_menu_with_profile_and_a_post_sign_out(client):
    _sign_in(client, OWNER)
    body = client.get("/chats").text
    assert 'class="account-menu"' in body
    assert 'initials="O"' in body
    assert 'href="/me"' in body
    assert '<form id="sign-out-form" method="post" action="/logout"' in body


def test_signed_out_page_has_no_avatar_menu(client):
    assert 'class="account-menu"' not in client.get("/signed-out").text


def test_me_lists_your_accounts_and_the_mcp_url_for_any_user(client, monkeypatch):
    monkeypatch.setenv("MCP_BASE_URL", "https://mcp.example.test/")
    _sign_in(client, GUEST)  # not an admin, holds Primary as a grant
    r = client.get("/me")
    assert r.status_code == 200
    assert GUEST in r.text and "Member" in r.text
    assert f'Primary <span class="note">(shared by {OWNER})' in r.text
    assert "https://mcp.example.test/mcp" in r.text


def test_me_without_mcp_base_url_says_so(client, monkeypatch):
    monkeypatch.delenv("MCP_BASE_URL", raising=False)
    _sign_in(client, OWNER)
    r = client.get("/me")
    assert "(yours)" in r.text
    assert "MCP_BASE_URL is not set" in r.text


def test_me_needs_sign_in(client):
    assert client.get("/me").status_code == 303
