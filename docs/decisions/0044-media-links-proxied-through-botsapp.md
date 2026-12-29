# 0044 — Media download links go through botsapp; the files stay in Tigris

**Status:** Decided (2026-12). Changes the link 0017 hands out, not where files are stored.

## Context

A scheduled digest could not open two PDF attachments: the client's network settings blocked
`fly.storage.tigris.dev`. Allowing it opens a host shared by every Tigris customer, so a malicious
message could try to make an unattended run send data to someone else's bucket there.

## Decision

- `get_media()` still uploads documents and video to Tigris and deletes them after 15 minutes. It
  returns `MCP_BASE_URL/media/<token>/<filename>`, and mcp-server streams the object from Tigris.
  A client only has to allow this host.
- The route needs no login. The permission is a 256-bit random token, valid 15 minutes, as the
  presigned URL was. Tokens live in memory, so a restart ends every link.
- Files are third-party content on the same origin as the admin UI: always `attachment`, with
  `nosniff` and a sandbox CSP. Tokens are redacted from uvicorn's access log.

## Considered

- **A custom domain on the bucket** needs a CNAME on a domain we own; `botsapp.fly.dev` isn't one.
- **A presigned URL on the bucket's own hostname** (`<bucket>.t3.storage.dev`, virtual-hosted
  style) would also be narrow to allow, with no proxy, but the client then needs a second host.
- **Storing files on the Machine** drops Tigris; rejected, storage stays in Tigris.

## Consequences

- Downloads now pass through the Machine's bandwidth.
- Links assume one Machine (0013); a second would not know the token.
