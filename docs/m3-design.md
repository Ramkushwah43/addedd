# M3 design notes

## Request path

`FastAPI routes -> services -> existing M2 Repository -> SQLite`

HTTP schemas reject unknown fields. Services repeat business validation so
non-HTTP callers receive the same rules. Alembic revision
`0002_m3_api_support` adds the durable idempotency response table.

## Local API boundary

All `/v1` routes require one bearer token. The launch module binds only to a
loopback address. Middleware bounds request bodies, applies a per-client sliding
window limit, and records method, path, status, elapsed time, and run ID without
recording request bodies or tokens.

## Writes and retries

Every mutation requires an `Idempotency-Key`. The key is bound to method, route,
resource, and canonical request content. A retry with the same content receives
the saved response; reuse with different content conflicts. Resource versions
are exposed as ETags; clients send the ETag in `If-Match` for edits and deletes.

## Calendar and files

Event wall-clock values are paired with an IANA timezone. Nonexistent local
times are rejected; ambiguous times can select `fold`. Daily, weekly, and
monthly recurrence can be bounded by count or date, and exceptions cancel or
move an occurrence. File endpoints accept a configured workspace name and
relative path only, reject traversal and symlink/junction components, and
handle bounded UTF-8 text. Replacements and deletion use content ETags.

## Hooks and compatibility

Task/event hooks are configured as fixed argument arrays and run without a
shell, with a timeout and restricted environment. Hook failures are logged and
do not roll back committed data. `/v1` is the stable API prefix; a future
breaking API can use `/v2`, while additions remain backward compatible.
