"""
Admin UI login (docs/decisions/0026).

Browser flow with AuthKit as the OpenID Connect provider: ``/login`` redirects
to AuthKit, ``/auth/callback`` exchanges the code, and the HTTP-only session
cookie then holds WorkOS's *sealed session* (docs/decisions/0037): the access
and refresh tokens, encrypted. Each request validates the access token and,
once it has expired, refreshes it with WorkOS, so a session WorkOS has ended
(sign-out, revocation, its own session length or inactivity limits) stops
working here at the next refresh. ``/logout`` (POST) ends the WorkOS session
too, by redirecting through its logout endpoint.

The session only says who the caller is. Everything else — does this person
have a ``users`` row, are they an admin, do they own or hold the account — is
looked up per request, so a demotion or revocation applies on the next click.

The WorkOS API is behind the ``AuthKitClient`` protocol so tests (and any
future provider swap) never touch the network. ``WorkOSAuthKitClient`` is the
real implementation; its request shapes follow WorkOS's User Management API
and have not yet been exercised against a live environment.

Route policy (``_policy``):

* ``/users``                                    — admins only
* ``/accounts/create``, ``/accounts/*/delete``, ``/accounts/*/key/*`` — admins only
* ``/me`` (your profile and MCP setup) — any user
* ``/`` (and legacy ``/accounts``), plus the rest of ``/accounts*`` (grant,
  revoke, select, session/*) — any user; handlers check that the account in
  the path is theirs (owner) or that they are an admin (``_manageable``) for
  anything that mutates it. ``/`` lists every account the caller owns or was
  granted, each with its own live pairing controls inline (0029: this used
  to be a separate, single-selected-account "Session" page requiring
  ownership of *that* account just to view it — merged here since the
  per-account ownership check already lived in each mutating handler, not
  in the page-level policy).
* ``/chats*``                      — anyone holding the selected account
* ``/login``, ``/auth/callback``, ``/logout``, ``/signed-out`` — public
  (``POST /logout`` still checks the Origin)

Which account the Chats page acts on is the ``botsapp_account`` cookie (set by
``/accounts/<id>/select``), validated on every request against what the user
may select: their own and granted accounts, plus every account for an admin.

CSRF: the session cookie is ``SameSite=Lax`` and every state-changing request,
sign-out included, must carry an ``Origin`` (or ``Referer``) matching this
host. The hand-rolled forms carry no token.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode, urlparse

import jwt
from itsdangerous import BadSignature, URLSafeSerializer
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route
from workos import AsyncWorkOSClient, TransportError, WorkOSError
from workos.session import (
    AuthenticateWithSessionCookieFailureReason,
    seal_session_from_auth_response,
    unseal_data,
)

import botsapp.state as state
from botsapp.admin import templates
from botsapp.admin.directory import DirectoryError, UserDirectory, WorkOSUserDirectory
from botsapp.admin.prefix import PREFIX, p

logger = logging.getLogger(__name__)

DEFAULT_ACCOUNT_ID = "default"
SESSION_COOKIE = "botsapp_session"
ACCOUNT_COOKIE = "botsapp_account"
STATE_COOKIE = "botsapp_oauth"
# The cookie's own lifetime is only a backstop: how long a session lasts is
# WorkOS's call (dashboard: maximum session length, inactivity timeout), which
# applies whenever the access token is refreshed.
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
STATE_TTL_SECONDS = 10 * 60
MIN_SECRET_LENGTH = 32

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_PUBLIC_PATHS = {p("/login"), p("/auth/callback"), p("/logout"), p("/signed-out")}


# ── AuthKit client ───────────────────────────────────────────────────────────


class AuthError(Exception):
    """The provider refused or failed the code exchange."""


@dataclass(frozen=True)
class AuthUser:
    email: str
    email_verified: bool
    organization_id: str | None = None
    # The WorkOS sealed session to store in the session cookie.
    sealed_session: str = ""


@dataclass(frozen=True)
class SessionCheck:
    """A valid session: who it belongs to, and the re-sealed session to write
    back to the cookie when the access token was just refreshed."""

    email: str
    refreshed: str | None = None
    # Display only (the header's avatar menu, /me): never used to authorize.
    name: str = ""
    picture: str = ""


class AuthKitClient(Protocol):
    def authorization_url(self, *, redirect_uri: str, state: str) -> str: ...

    async def exchange_code(self, code: str) -> AuthUser: ...

    async def check_session(self, sealed: str) -> SessionCheck | None:
        """The session's owner, refreshing an expired access token; None once
        the session is invalid or WorkOS has ended it."""
        ...

    def logout_url(self, sealed: str, *, return_to: str) -> str | None:
        """WorkOS's logout URL for this session, or None if it can't be read."""
        ...


def session_cookie_key(secret: bytes) -> str:
    """The Fernet key that seals WorkOS sessions, derived from the admin
    session secret so there's no second secret to provision."""
    digest = hmac.new(secret, b"botsapp-admin-workos-session", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode()


def _profile_of(user: dict[str, Any] | None) -> tuple[str, str]:
    """(display name, https photo URL) from a WorkOS user, either possibly empty.
    The photo is whatever the sign-in provider gave WorkOS (e.g. Google's)."""
    user = user or {}
    parts = (user.get("first_name"), user.get("last_name"))
    name = " ".join(x.strip() for x in parts if isinstance(x, str) and x.strip())
    if not name and isinstance(user.get("name"), str):
        name = user["name"].strip()
    picture = user.get("profile_picture_url")
    if not isinstance(picture, str) or not picture.startswith("https://"):
        picture = ""
    return name, picture


def _email_of(user: dict[str, Any] | None) -> str | None:
    email = (user or {}).get("email")
    return email.strip().lower() if isinstance(email, str) and email.strip() else None


class WorkOSAuthKitClient:
    """AuthKit login via the official ``workos`` SDK: authorize URL, code
    exchange, and WorkOS's sealed-session cookie (validate, refresh, logout)."""

    def __init__(
        self,
        client: AsyncWorkOSClient,
        organization_id: str | None = None,
        *,
        cookie_password: str,
    ) -> None:
        self._client = client
        self._organization_id = organization_id
        self._cookie_password = cookie_password

    def authorization_url(self, *, redirect_uri: str, state: str) -> str:
        return self._client.user_management.get_authorization_url(
            redirect_uri=redirect_uri,
            provider="authkit",
            state=state,
            organization_id=self._organization_id,
        )

    async def exchange_code(self, code: str) -> AuthUser:
        try:
            response = await self._client.user_management.authenticate_with_code(code=code)
        except (WorkOSError, TransportError) as exc:
            raise AuthError(f"WorkOS authenticate failed: {exc}") from exc
        email = response.user.email.strip().lower()
        sealed = seal_session_from_auth_response(
            access_token=response.access_token,
            refresh_token=response.refresh_token,
            # Only what this app reads; a refresh replaces it with WorkOS's copy.
            user={
                "id": response.user.id,
                "email": email,
                "first_name": response.user.first_name,
                "last_name": response.user.last_name,
                "profile_picture_url": response.user.profile_picture_url,
            },
            cookie_password=self._cookie_password,
        )
        return AuthUser(
            email=email,
            email_verified=response.user.email_verified,
            organization_id=response.organization_id,
            sealed_session=sealed,
        )

    async def check_session(self, sealed: str) -> SessionCheck | None:
        session = self._client.user_management.load_sealed_session(
            session_data=sealed, cookie_password=self._cookie_password
        )
        # Local work only (decrypt + JWT check), but the first call fetches the
        # signing keys over the network, so keep it off the event loop.
        result = await asyncio.to_thread(session.authenticate)
        if result.authenticated:
            return self._check(result)
        if (
            getattr(result, "reason", None)
            != AuthenticateWithSessionCookieFailureReason.INVALID_JWT
        ):
            return None  # unreadable cookie (e.g. one from before 0037): sign in again
        # An expired (or otherwise rejected) access token: ask WorkOS for a new
        # one. This is where a session WorkOS has ended is noticed.
        refreshed = await session.refresh(organization_id=self._organization_id)
        if not refreshed.authenticated:
            logger.info("admin session refresh refused: %s", getattr(refreshed, "reason", "?"))
            return None
        return self._check(refreshed, getattr(refreshed, "sealed_session", None))

    def _check(self, result: Any, refreshed: str | None = None) -> SessionCheck | None:
        email = self._accepted_email(result)
        if not email:
            return None
        return SessionCheck(email, refreshed, *_profile_of(getattr(result, "user", None)))

    def _accepted_email(self, result: Any) -> str | None:
        """The session's email if it still passes the callback's identity
        checks: the configured organization, and an email not known to be
        unverified. (The sign-in cookie's minimal user carries no
        ``email_verified``; WorkOS's copy after a refresh does.)"""
        if self._organization_id and getattr(result, "organization_id", None) != (
            self._organization_id
        ):
            return None
        user = getattr(result, "user", None) or {}
        if user.get("email_verified") is False:
            return None
        return _email_of(user)

    def logout_url(self, sealed: str, *, return_to: str) -> str | None:
        # The session id is the access token's `sid` claim. The token may have
        # expired by now, so read it without validating: it came out of our
        # own encrypted cookie, and the worst a stale id does is sign out
        # nothing at WorkOS.
        try:
            session = unseal_data(sealed, self._cookie_password)
            claims = jwt.decode(session["access_token"], options={"verify_signature": False})
            sid = claims["sid"]
        except Exception:  # noqa: BLE001 — any unreadable cookie means "no session to end"
            return None
        if not isinstance(sid, str) or not sid:
            return None
        return self._client.user_management.get_logout_url(session_id=sid, return_to=return_to)


# ── Config ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AdminAuthConfig:
    client: AuthKitClient | None
    secret: bytes
    base_url: str
    organization_id: str | None = None
    # WorkOS membership management for the Users page; None means the page
    # edits only the local users table (dev / private-admin mode).
    directory: UserDirectory | None = None
    # The SDK client behind `client`/`directory`, kept so shutdown can close it.
    workos_client: AsyncWorkOSClient | None = None
    # Set only by LOCAL_DEV_DISABLE_AUTH: every request acts as this user.
    dev_user: str | None = None

    async def aclose(self) -> None:
        if self.workos_client is not None:
            await self.workos_client.close()

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")

    @property
    def redirect_uri(self) -> str:
        return f"{self.base_url.rstrip('/')}{p('/auth/callback')}"

    @property
    def signed_out_url(self) -> str:
        """Where WorkOS sends the browser after its logout: register it as the
        environment's logout URI (workos/apply.sh)."""
        return f"{self.base_url.rstrip('/')}{p('/signed-out')}"


# Set by admin.app's lifespan (tests assign it directly), like state.db.
config: AdminAuthConfig | None = None


def config_from_env() -> AdminAuthConfig:
    """Build the config from the environment, or raise with everything missing."""
    # LOCAL_DEV_DISABLE_AUTH (shared with the MCP server) is the one opt-out, for
    # local development. Deliberately not an implicit fallback: with login
    # unconfigured and it unset, startup fails.
    if os.environ.get("LOCAL_DEV_DISABLE_AUTH", "").strip().lower() in ("1", "true", "yes"):
        dev_user = os.environ.get("BOTSAPP_ADMIN_EMAIL", "").strip().lower()
        if not dev_user:
            raise RuntimeError("LOCAL_DEV_DISABLE_AUTH needs BOTSAPP_ADMIN_EMAIL to act as")
        logger.warning(
            "LOCAL_DEV_DISABLE_AUTH is set — the admin UI has NO login and acts as %s. "
            "Never set this outside local development.",
            dev_user,
        )
        return AdminAuthConfig(client=None, secret=b"", base_url="", dev_user=dev_user)

    env = {
        k: os.environ.get(k, "").strip()
        for k in (
            "WORKOS_CLIENT_ID",
            "WORKOS_API_KEY",
            "ADMIN_BASE_URL",
            "BOTSAPP_SESSION_SECRET",
        )
    }
    missing = [k for k, v in env.items() if not v]
    if missing:
        raise RuntimeError(f"Admin UI login is not configured; missing: {', '.join(missing)}")
    if len(env["BOTSAPP_SESSION_SECRET"]) < MIN_SECRET_LENGTH:
        raise RuntimeError(
            f"BOTSAPP_SESSION_SECRET must be at least {MIN_SECRET_LENGTH} characters"
        )
    org = os.environ.get("WORKOS_ORG_ID", "").strip() or None
    workos = AsyncWorkOSClient(api_key=env["WORKOS_API_KEY"], client_id=env["WORKOS_CLIENT_ID"])
    secret = env["BOTSAPP_SESSION_SECRET"].encode()
    return AdminAuthConfig(
        client=WorkOSAuthKitClient(workos, org, cookie_password=session_cookie_key(secret)),
        directory=WorkOSUserDirectory(workos, org) if org else None,
        workos_client=workos,
        secret=secret,
        base_url=env["ADMIN_BASE_URL"].rstrip("/"),
        organization_id=org,
    )


# ── Signed cookies ───────────────────────────────────────────────────────────


_STATE_PURPOSE = "oauth-state"


def _serializer(secret: bytes, purpose: str) -> URLSafeSerializer:
    # The purpose is the salt, so a cookie signed for one use (e.g. the login
    # state) can never be replayed as another (a session).
    return URLSafeSerializer(secret, salt=f"botsapp-admin-{purpose}")


def _sign(secret: bytes, payload: dict[str, Any], ttl: int, purpose: str = _STATE_PURPOSE) -> str:
    return _serializer(secret, purpose).dumps({**payload, "x": int(time.time()) + ttl})


def _unsign(
    secret: bytes, token: str | None, purpose: str = _STATE_PURPOSE
) -> dict[str, Any] | None:
    """The payload if the signature is valid and unexpired, else None."""
    if not token or not secret:
        return None
    try:
        payload = _serializer(secret, purpose).loads(token)
    except BadSignature:
        return None
    if not isinstance(payload, dict) or payload.get("x", 0) < time.time():
        return None
    return payload


async def _identify(cfg: AdminAuthConfig, request: Request) -> SessionCheck | None:
    """Who is calling: the dev user, or the owner of a valid WorkOS session."""
    if cfg.dev_user:
        return SessionCheck(cfg.dev_user)
    sealed = request.cookies.get(SESSION_COOKIE)
    if not sealed or cfg.client is None:
        return None
    try:
        return await cfg.client.check_session(sealed)
    except Exception:  # noqa: BLE001 — never let a session check crash a page; sign in again
        logger.exception("admin session check failed")
        return None


def _safe_next(target: str | None) -> str:
    """Only same-site relative paths: no scheme, no `//host`, no backslashes."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return p("/")


# ── Policy ───────────────────────────────────────────────────────────────────


def _policy(path: str) -> str:
    if PREFIX and path.startswith(PREFIX):
        path = path[len(PREFIX) :] or "/"
    if path.startswith("/users"):
        return "admin"
    if path == "/accounts/create" or (path.startswith("/accounts/") and path.endswith("/delete")):
        return "admin"
    if path.startswith("/accounts/") and "/key/" in path:
        return "admin"
    if path in ("/", "/me") or path.startswith("/accounts"):
        return "user"  # the handlers check ownership of the account in the path
    return "member"


def _origin_ok(cfg: AdminAuthConfig, request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return False
    allowed = {request.headers.get("host"), urlparse(cfg.base_url).netloc} - {None, ""}
    return urlparse(source).netloc in allowed


def _denied(status: int, message: str) -> Response:
    return HTMLResponse(
        templates.message_page("Access denied", html.escape(message)), status_code=status
    )


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        cfg = config
        if cfg is None:
            return PlainTextResponse("Admin login is not configured", status_code=503)
        if request.url.path in _PUBLIC_PATHS:
            return await call_next(request)

        identity = await _identify(cfg, request)
        response = await self._authorize(cfg, request, call_next, identity)
        if identity is not None and identity.refreshed:
            _set_cookie(response, cfg, SESSION_COOKIE, identity.refreshed, SESSION_TTL_SECONDS)
        elif identity is None and request.cookies.get(SESSION_COOKIE):
            response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    async def _authorize(
        self,
        cfg: AdminAuthConfig,
        request: Request,
        call_next: RequestResponseEndpoint,
        identity: SessionCheck | None,
    ) -> Response:
        email = identity.email if identity else None
        if not email:
            if request.method in _SAFE_METHODS:
                query = urlencode({"next": request.url.path})
                return RedirectResponse(url=f"{p('/login')}?{query}", status_code=303)
            return PlainTextResponse("Not signed in", status_code=401)

        assert state.db is not None
        user = await state.db.get_user(email)
        if user is None:
            return _denied(403, f"{email} is not a botsapp user.")
        if (
            request.method not in _SAFE_METHODS
            and not cfg.dev_user
            and not _origin_ok(cfg, request)
        ):
            return _denied(403, "Cross-site request refused.")

        policy = _policy(request.url.path)
        if policy == "admin" and not user["is_admin"]:
            return _denied(403, "Administrators only.")

        mine = await state.db.list_accounts_for_user(email)
        selectable = await state.db.list_accounts() if user["is_admin"] else mine
        account_id = _resolve_account(request, email, mine, selectable)
        if policy == "member" and account_id not in {a["id"] for a in mine}:
            if account_id is not None and user["is_admin"]:
                return _denied(
                    403,
                    f"You can administer the '{account_id}' account but don't hold it, so its "
                    "chats aren't yours to view. Chats opens only for an account you own or "
                    "were shared; pick one of those in the header, or ask its owner to share it.",
                )
            return _denied(403, "You don't have access to a WhatsApp account.")

        request.state.user = user
        request.state.account = account_id
        token = templates.nav.set(
            templates.NavContext(
                email=email,
                name=identity.name if identity else "",
                picture=identity.picture if identity else "",
                is_admin=bool(user["is_admin"]),
                accounts=tuple((a["id"], a["label"] or a["id"]) for a in selectable),
                account=account_id or "",
            )
        )
        try:
            return await call_next(request)
        finally:
            templates.nav.reset(token)


def _resolve_account(
    request: Request, email: str, mine: list[dict[str, Any]], selectable: list[dict[str, Any]]
) -> str | None:
    """The account this request acts on: the cookie if the user may select it,
    else one they own (the default if it's theirs), else one shared with them,
    else (admins) the first overall. Owned comes first so someone who owns an
    account and has also been granted the default lands on their own."""
    ids = {a["id"] for a in selectable}
    chosen = request.cookies.get(ACCOUNT_COOKIE)
    if chosen in ids:
        return chosen
    owned = [a["id"] for a in mine if a["owner_email"] == email]
    shared = [a["id"] for a in mine if a["owner_email"] != email]
    for group in (owned, shared):
        if DEFAULT_ACCOUNT_ID in group:
            return DEFAULT_ACCOUNT_ID
        if group:
            return group[0]
    return next(iter(sorted(ids)), None)


# ── Routes ───────────────────────────────────────────────────────────────────


def _set_cookie(response: Response, cfg: AdminAuthConfig, name: str, value: str, ttl: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=ttl,
        httponly=True,
        secure=cfg.secure_cookies,
        samesite="lax",
        path="/",
    )


async def login(request: Request) -> Response:
    cfg = config
    assert cfg is not None
    if cfg.client is None:  # dev mode: nothing to log in to
        return RedirectResponse(url="/", status_code=303)
    nonce = secrets.token_urlsafe(24)
    cookie = _sign(
        cfg.secret,
        {"s": nonce, "n": _safe_next(request.query_params.get("next"))},
        STATE_TTL_SECONDS,
        _STATE_PURPOSE,
    )
    url = cfg.client.authorization_url(redirect_uri=cfg.redirect_uri, state=nonce)
    response = RedirectResponse(url=url, status_code=303)
    _set_cookie(response, cfg, STATE_COOKIE, cookie, STATE_TTL_SECONDS)
    return response


async def auth_callback(request: Request) -> Response:
    cfg = config
    assert cfg is not None and state.db is not None
    if cfg.client is None:
        return RedirectResponse(url="/", status_code=303)

    pending = _unsign(cfg.secret, request.cookies.get(STATE_COOKIE), _STATE_PURPOSE)
    returned = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    if not pending or not code or not hmac.compare_digest(str(pending.get("s", "")), returned):
        return PlainTextResponse("Login expired or invalid. Start again.", status_code=400)

    try:
        user = await cfg.client.exchange_code(code)
    except AuthError as exc:
        logger.warning("admin login failed: %s", exc)
        return _denied(502, "Sign-in failed. Try again.")
    if not user.email_verified:
        return _denied(403, "Verify your email with the sign-in provider first.")
    if cfg.organization_id and user.organization_id != cfg.organization_id:
        return _denied(403, f"{user.email} is not a member of this organization.")
    if await state.db.get_user(user.email) is None:
        return _denied(403, f"{user.email} hasn't been invited. Ask an administrator.")

    await _mirror_role(cfg, user.email)

    response = RedirectResponse(url=_safe_next(str(pending.get("n", p("/")))), status_code=303)
    _set_cookie(response, cfg, SESSION_COOKIE, user.sealed_session, SESSION_TTL_SECONDS)
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


async def _mirror_role(cfg: AdminAuthConfig, email: str) -> None:
    """Refresh the local ``is_admin`` mirror from the live WorkOS role at sign-in,
    so a role changed in the WorkOS dashboard converges. Best effort: a WorkOS
    outage keeps the stored value. The bootstrap admin is never demoted here, so
    a missing WorkOS role can't lock the owner out of their own deployment."""
    assert state.db is not None
    if cfg.directory is None:
        return
    try:
        role = await cfg.directory.get_role(email)
    except DirectoryError as exc:
        logger.warning("could not refresh role for %s: %s", email, exc)
        return
    if role is None:
        return
    bootstrap = os.environ.get("BOTSAPP_ADMIN_EMAIL", "").strip().lower()
    await state.db.set_user_admin(email, role == "admin" or email == bootstrap)


async def logout(request: Request) -> Response:
    """POST: end the WorkOS session too, by sending the browser through WorkOS's
    logout endpoint, which comes back to ``/signed-out``. GET (an old link or
    bookmark) only offers the button, so no other site can sign anyone out."""
    cfg = config
    assert cfg is not None
    if request.method != "POST":
        return HTMLResponse(templates.sign_out_page())
    if not cfg.dev_user and not _origin_ok(cfg, request):
        return _denied(403, "Cross-site request refused.")
    sealed = request.cookies.get(SESSION_COOKIE)
    url = None
    if sealed and cfg.client is not None:
        url = cfg.client.logout_url(sealed, return_to=cfg.signed_out_url)
    response = RedirectResponse(url=url or p("/signed-out"), status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


async def signed_out(_request: Request) -> Response:
    return HTMLResponse(
        templates.message_page(
            "Signed out",
            f'You have been signed out. <a href="{p("/login")}">Sign in again</a>.',
        )
    )


routes = [
    Route(p("/login"), login),
    Route(p("/auth/callback"), auth_callback),
    Route(p("/logout"), logout, methods=["GET", "POST"]),
    Route(p("/signed-out"), signed_out),
]
