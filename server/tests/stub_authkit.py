"""A stand-in for WorkOS AuthKit (admin/auth.py's ``AuthKitClient``), shared by
the admin UI tests — no network."""

import botsapp.admin.auth as auth


class StubAuthKit:
    """Stands in for WorkOS: codes map to the user the provider would return,
    and a sealed session is ``live:<email>`` (valid), ``expired:<email>`` (needs
    a refresh) or anything else (unreadable). Emails in ``ended`` are sessions
    WorkOS has ended, so their refresh is refused."""

    def __init__(self) -> None:
        self.users: dict[str, auth.AuthUser] = {}
        self.fail = False
        self.ended: set[str] = set()

    def authorization_url(self, *, redirect_uri: str, state: str) -> str:
        return f"https://authkit.test/authorize?redirect_uri={redirect_uri}&state={state}"

    async def exchange_code(self, code: str) -> auth.AuthUser:
        if self.fail or code not in self.users:
            raise auth.AuthError("bad code")
        user = self.users[code]
        return auth.AuthUser(
            user.email, user.email_verified, user.organization_id, f"live:{user.email}"
        )

    async def check_session(self, sealed: str) -> auth.SessionCheck | None:
        kind, _, email = sealed.partition(":")
        if kind == "live":
            return auth.SessionCheck(email)
        if kind == "expired" and email not in self.ended:
            return auth.SessionCheck(email, refreshed=f"live:{email}")
        return None

    def logout_url(self, sealed: str, *, return_to: str) -> str | None:
        kind, _, email = sealed.partition(":")
        if kind not in ("live", "expired"):
            return None
        return f"https://authkit.test/logout?session_id=sid-{email}&return_to={return_to}"
