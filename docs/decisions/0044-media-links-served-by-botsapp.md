# 0044 — Media download links are served by botsapp, not Tigris

**Status:** Decided (2026-12). Supersedes 0017's storage choice; its reason for using a link stands.

## Context

A scheduled digest could not open two PDF attachments: the client's network settings blocked
`fly.storage.tigris.dev`. Allowing it opens a host shared by every Tigris customer, so a malicious
message could try to make an unattended run send data to someone else's bucket there.

## Decision

- `get_media()` writes documents and video to a temporary file on the Machine and returns
  `MCP_BASE_URL/media/<token>/<filename>`, served by mcp-server. A client only allows this host.
- The route needs no login. The permission is a 256-bit random token, valid 15 minutes, as the
  presigned URL was. Tokens live in memory, so a restart ends every link.
- Files are third-party content on the same origin as the admin UI: always `attachment`, with
  `nosniff` and a sandbox CSP, so a browser never renders or scripts them.
- Tokens are redacted from uvicorn's access log. Live files are capped at 500 MB in total.
- Tigris, `boto3` and the `BUCKET_NAME`/`AWS_*` settings are removed. Links no longer need
  setting up: they work wherever `MCP_BASE_URL` is set, and otherwise the file is embedded.

## Consequences

- Attachment bytes no longer go to a third party.
- Links assume one Machine (0013); a second would not have the file.
- Downloads now use this Machine's bandwidth and disk.
- An existing deployment can delete its Tigris secrets and bucket.
