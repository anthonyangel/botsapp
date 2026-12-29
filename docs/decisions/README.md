# Decision log

Lightweight architecture-decision records for `botsapp`. Read in order — each builds on the last.

- [0001 — Keep the custom FastMCP server; treat the WhatsApp bridge as swappable](0001-keep-custom-fastmcp-server.md)
- [0002 — Fly.io hosting mechanics: `flyctl mcp-server` and the remote-MCP blueprint don't apply](0002-flyio-hosting-mechanics.md)
- [0003 — Authentication & authorization: `GoogleProvider` + email allowlist + `restrict_tag`](0003-google-oauth-authn-authz.md) *(provider choice superseded by 0005; allowlist/`restrict_tag` reasoning still stands)*
- [0004 — Enforced chat allowlist + a network-private admin UI](0004-chat-allowlist-and-admin-ui.md)
- [0005 — Switch authentication from `GoogleProvider` to WorkOS AuthKit](0005-authkit-oauth-provider.md)
- 0006 — Bridge abstraction (WuzAPI/WAHA): referenced throughout the codebase but the record itself was never committed — see the note at the end of 0007.
- [0007 — Move `chat_metadata` off Postgres onto SQLite; drop Postgres from the default stack](0007-sqlite-for-metadata-store.md)
- [0008 — Remove WuzAPI; WAHA is the only bridge provider](0008-remove-wuzapi-waha-only.md)
- [0009 — Replace aioresponses with aresponses for aiohttp test mocking](0009-aresponses-for-http-mocking.md)
- [0010 — Drop Cloudflare Tunnel/Access; Fly.io's own HTTPS + AuthKit is the whole exposure story](0010-drop-cloudflare-two-provider-deploy.md) *(supersedes the Cloudflare-related parts of 0001/0002/0003)*
- [0011 — WorkOS JWT Template replaces `WorkOSTokenVerifier`; real `aud` validation restored](0011-jwt-template-drops-workostokenverifier.md) *(supersedes the verifier-construction half of 0005's addendum)*
- [0012 — `AuthKitProvider` advertises a trailing-slash issuer; blocks every real login](0012-authkitprovider-issuer-trailing-slash-bug.md) *(open bug, not fixed by 0011)*
- [0013 — `mcp-server`/`admin-ui` deploy as one Fly Machine, two processes; `waha` stays separate](0013-single-fly-app-shared-volume.md) *(amends the app count in 0010)*
- [0014 — Transcribe voice notes via OpenAI's transcription API, not a local model](0014-openai-whisper-api-for-voice-transcription.md)
- [0015 — Email allowlist moves from `ALLOWED_EMAILS` env var into the shared DB](0015-email-allowlist-in-db.md)
- [0016 — Bound WAHA media lifetime to 7 days; grow the deployed volume to 5GB](0016-bound-media-lifetime-and-grow-waha-volume.md) *(supersedes the media-persistence part of 0007)*
- [0017 — Video/documents leave get_media() as a Tigris presigned link, not an embedded blob](0017-tigris-presigned-links-for-media.md)
- [0018 — MCP spec conformance pass on the read tools](0018-mcp-spec-conformance-pass.md) *(amends 0017's return shape)*
- [0019 — Map WAHA payloads as the NOWEB engine emits them](0019-noweb-aware-waha-mapping.md)
- [0020 — Renovate (self-hosted, via GitHub Actions) for dependency updates](0020-renovate-dependency-management.md)
- [0021 — Renovate runs on GITHUB_TOKEN when no RENOVATE_TOKEN exists, and fails loudly](0021-renovate-token-fallback.md) *(supersedes part of 0020)*
- [0022 — Renovate: fewer, grouped PRs; no Python-minor PRs; fix the WAHA digest pin](0022-renovate-tidy-and-waha-pin-fix.md) *(changes parts of 0020)*
- [0023 — WAHA: NOWEB engine everywhere, on version-pinned images (no `dev` tags)](0023-waha-noweb-version-pinned-images.md) *(supersedes the dev-arm note in 0007 and parts of 0022)*
- [0024 — `choose_group`: an interactive picker on MCP 2026-07-28 (requires FastMCP 4)](0024-interactive-choose-group.md)
- [0025 — Multi-tenancy: users, accounts, grants, per-viewer chat access](0025-multi-tenancy-users-accounts-grants.md) *(login mechanism deferred to 0026)*
- [0026 — Admin login via AuthKit, one WorkOS org, and the authn/authz split](0026-admin-login-authkit-single-org-authn-authz-split.md) *(will supersede the no-login-admin invariant in 0004/0013 once implemented; amends the "no WorkOS RBAC" stance)*
- [0027 — Per-account scoped WAHA session keys, encrypted in the database](0027-scoped-waha-session-keys.md) *(amends 0025; implemented against a stub, not yet verified live)*
- [0028 — Admin UI goes public on one port, via Caddy and an `/admin` prefix](0028-caddy-fronted-admin-ui-public-prefix.md) *(supersedes the no-public-admin-ui framing in 0004/0013/0026)*
- [0029 — Session and Accounts pages merged; pairing is per account, not per "selected account"](0029-session-and-accounts-pages-merged.md) *(amends 0025/0026: drops the `"owner"` route-policy tier)*
- [0030 — Multi-tenancy cleanup: legacy tables and transition fallbacks removed](0030-multi-tenancy-cleanup-legacy-tables-and-fallbacks-removed.md) *(completes 0025/0026; amends 0027/0028: scoped keys mandatory, `ADMIN_DISABLE_AUTH` gone)*
- [0031 — Inviting a user also creates their WhatsApp account](0031-invite-creates-the-invitees-account.md) *(amends 0025/0029: user and account are no longer two admin steps)*
- [0032 — Admin UI moves from Material Design Lite to Web Awesome](0032-admin-ui-web-awesome-replaces-mdl.md) *(replaces the never-recorded MDL choice; no build step, no JS framework)*
- [0033 — WhatsApp labels/lists as a read-only chat filter](0033-whatsapp-labels-as-a-read-only-chat-filter.md) *(adds a data source alongside tags; nothing copied into SQLite)*
- [0034 — Admin UI shows and edits WhatsApp labels](0034-admin-ui-shows-and-edits-whatsapp-labels.md) *(separate Labels column, owner-only writes via the admin key; amends 0033's read-only bullet for the admin UI only)*
- [0035 — ElevenLabs Scribe replaces OpenAI whisper-1 for voice-note transcription](0035-elevenlabs-scribe-as-a-free-tier-transcription-backend.md) *(supersedes 0014's provider choice only; opt-in and fail-silent rules unchanged)*
- [0036 — Self-host per person: single-tenant is the portable shape; WorkOS stays the default login behind a narrow seam](0036-self-host-per-person-and-the-auth-seam.md) *(extends 0025/0026; no behaviour change to the multi-tenant path)*
- [0037 — Admin session is WorkOS's sealed session, and sign-out ends it at WorkOS](0037-admin-session-workos-sealed-session.md) *(supersedes 0026's email-only session cookie; the authn/authz split stands)*
- [0038 — Renovate platform-automerges dev tooling and GitHub Actions minor/patch bumps; CI is a required check on `main`](0038-renovate-automerge-dev-tooling-and-actions.md) *(changes the no-automerge parts of 0020 and the dev-tooling grouping in 0022)*
- [0039 — Publish an Agent Skill over MCP](0039-skills-over-mcp.md) *(adds guidance alongside `_INSTRUCTIONS`; supersedes nothing)*
- [0040 — MCP can read the WhatsApp connection state, but not change it](0040-mcp-reads-connection-state.md) *(amends 0004: status is readable over MCP; pairing and allowlisting stay in the admin UI)*
- [0041 — Digest groups live in botsapp; the digest and its wording live in the agent](0041-digest-settings-in-admin-ui.md) *(adds to 0004/0007; supersedes nothing)*
- [0042 — A tag manager as an MCP App](0042-tag-manager-mcp-app.md) *(adds a UI over MCP)*
- [0043 — A digest skill and a setup prompt](0043-digest-skill-and-setup-prompt.md) *(extends 0039/0041)*
- [0044 — Media download links go through botsapp; the files stay in Tigris](0044-media-links-proxied-through-botsapp.md) *(extends 0017)*
- [0045 — Tag aliases, per person, applied when searching](0045-tag-aliases.md) *(adds to 0007/0025; supersedes nothing)*

This log exists because the project's first build (WuzAPI + a hand-rolled server, full write access, no auth) silently diverged from an earlier plan (WAHA, native read-only MCP) with nothing recorded about why. Add a new numbered entry here for the next architectural pivot instead of letting it happen unrecorded again — supersede old records explicitly (name which parts, as 0010/0011/0013 do above) rather than editing or deleting them.

**Decision records and implementation plans have different lifespans.** Records here are a permanent, append-only history — they stay even once superseded, because the point is knowing *what changed and why*, not just the current state. A `docs/plans/*.md` implementation plan is different: it's a one-time "here's exactly how I'm about to implement decision N" document, useful mainly while the work is in flight or under review. Once a plan has landed and its own decision record + the code are the durable truth, the plan itself is deleted rather than kept around as stale, drifting documentation (this happened once already — `message-store-auth-cleanup.md` and `admin-ui-and-chat-allowlist.md`, both fully implemented, were removed alongside adding 0013). Several records above still mention those two files by name for historical color, deliberately as plain text rather than a working link — treat a `docs/plans/...` mention in an old record as "see the record's own description of what was built," not as a live path.
