# 0037 — Admin session is WorkOS's sealed session, and sign-out ends it at WorkOS

**Status:** Decided and implemented (2026-12). Supersedes the session-cookie part of [0026](0026-admin-login-authkit-single-org-authn-authz-split.md) (decision 1's "signed HTTP-only session cookie holding only the email", and the 8 h itsdangerous cookie under *Implementation*). The authn/authz split in 0026 stands.

## Context

The admin UI's sign-out deleted botsapp's own cookie and showed a "Signed out" page, but never touched the user's AuthKit session. Clicking "Sign in again" went to AuthKit, which saw a live session and sent the browser straight back: signing out did not sign anyone out. The code knew (a comment in `logout` said AuthKit's session was "still live") and avoided bouncing into `/login` automatically, but did nothing to end it.

Separately, botsapp's cookie was valid for 8 hours on its own signature alone. Nothing WorkOS did to the session (sign-out elsewhere, revocation in the dashboard, its maximum session length or inactivity timeout) had any effect on it.

WorkOS's own guidance for server-side apps ([AuthKit sessions](https://workos.com/docs/authkit/sessions), its Python example) is to keep the *sealed session* — the access and refresh tokens, encrypted — in an HTTP-only cookie, validate the access token per request, refresh it when it expires, and sign out by deleting the cookie and redirecting to WorkOS's logout endpoint with the session id (the access token's `sid` claim), which returns to a configured logout URI. The docs show one cookie; they don't recommend a second app-session cookie alongside it, though their JS example tolerates one.

## Decision

- **One session cookie, holding WorkOS's sealed session.** `botsapp_session` now holds `seal_session_from_auth_response(...)` (Fernet-encrypted access token, refresh token and a minimal user) instead of an itsdangerous-signed email. The callback's checks are unchanged: verified email, org membership, an invited `users` row, role mirrored from WorkOS.
- **Per request:** the middleware validates the access token locally (`AsyncSession.authenticate`, JWKS-verified); once it has expired, `refresh()` asks WorkOS for a new one and the re-sealed session is written back. A refused refresh — the session ended at WorkOS — signs the user out here. Every check also re-applies the callback's identity checks that the token can answer: the session's organization must be the configured one (the refresh asks for it explicitly), and an email WorkOS reports as unverified is refused. An unreadable cookie (including every pre-0037 cookie) means "sign in again". Any exception in the check fails closed to the login redirect.
- **Sign-out is `POST /logout`**, Origin-checked like every other POST: delete the cookie and redirect to WorkOS's logout URL for the session's `sid`, with `return_to` = `<ADMIN_BASE_URL>/signed-out`, a public page that offers "Sign in again". The `sid` is read from the sealed access token *without* validating it, because it has usually expired by the time someone signs out; the cookie is our own encrypted value, so the read is trustworthy, and a stale id only fails to end anything. `GET /logout` (old links) only shows a sign-out button. The nav "Sign out" link is now that form.
- **The sealing key is derived from `BOTSAPP_SESSION_SECRET`** (HMAC-SHA256 with a fixed label → urlsafe-base64 Fernet key), not a new `WORKOS_COOKIE_PASSWORD` secret. The secret still signs the login-state cookie under its own itsdangerous salt. One fewer secret to provision; rotating it signs everyone out, as before.
- **Session lifetime is WorkOS's** (dashboard: Applications → Sessions — access-token duration, maximum session length, inactivity timeout). The cookie's own `max-age` is a 30-day backstop only.
- **Logout URI is configuration:** `workos/setup.sh` (self-hosters, [0036](0036-self-host-per-person-and-the-auth-seam.md)) and `workos/apply.sh <env> <base-url> <admin-base-url>` (the maintainer's environments) now also set `<base>/admin/signed-out` as the environment's default logout URI (`workos authkit logout-uris set`). Without it WorkOS shows an error page at the end of sign-out. Registered on the maintainer's production environment on 2026-12-03.
- **The admin UI's `AuthKitClient` seam (0036) grows two methods**, `check_session` and `logout_url`, so another provider would have to supply session validation/refresh and a logout redirect too (or return `None` from `logout_url`, which falls back to the local signed-out page).

## Consequences

- Signing out of the admin UI signs out of AuthKit; the next sign-in asks for credentials (or a passkey) again.
- A session WorkOS ends stops working in botsapp within one access-token lifetime, not up to 8 hours later. `authenticate()` is a local check, so revocation is noticed at the next refresh, not instantly: keep the access-token duration short.
- A refresh is a WorkOS API call roughly once per access-token lifetime per signed-in user; a WorkOS outage at that moment signs the user out rather than extending trust.
- Everyone signed in at deploy time is signed out once (old cookies are unreadable).
- The cookie is larger (encrypted JWT + refresh token, roughly 1.5–2.5 KB), still under the 4 KB browser limit.
- The MCP server is untouched: Claude's connection uses its own AuthKit OAuth tokens, and signing out of the admin UI doesn't end them.

## Not verified

Unit-tested against a stub and against the real SDK's sealing/unsealing; not yet exercised against live WorkOS (refresh, logout redirect, logout URI). Check after deploying: sign in, sign out, confirm AuthKit asks again.

## Alternatives considered

| Option | Why not |
|---|---|
| Keep botsapp's email cookie, add only a redirect to WorkOS logout (store `sid` beside the email) | Fixes sign-out, but the cookie still ignores everything else WorkOS does to the session for 8 h. Two sessions that can disagree is how the bug arose. |
| Two cookies: botsapp's plus the sealed session | No benefit over one; WorkOS's example uses one. |
| Server-side session store (revocable botsapp sessions) | More state and code for what WorkOS's refresh already gives within one access-token lifetime. |
| A separate `WORKOS_COOKIE_PASSWORD` secret, as in WorkOS's example | Another Fly secret (and restart) for no gain over deriving a key from the existing 32+ char secret with a distinct label. |
