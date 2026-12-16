# Milestone 3: service and API layer

## Scope

M3 adds an HTTP boundary and service rules over the existing M2 repository. It
does not add an LLM gateway, remote integrations, or a UI. The supplied source
does not define a separately titled “M3.3” section; this implementation follows
the complete M3 requirements listed in the backend/agent and milestone guides.

## Deliverables

- FastAPI v1 routes for tasks, notes, events, and explicitly allowed workspace files.
- Service layer independent of HTTP for validation, calendar recurrence, and file access.
- Loopback-only Uvicorn launch and one bearer token for protected routes.
- Alembic M3 revision to persist idempotency keys and responses.
- ETags and required `If-Match` for record edits/deletes and file replacement/deletion.
- Request-size and per-client rate limits, safe JSON errors, request IDs, and observation.
- Recurring calendar events with IANA zones, DST handling, and occurrence exceptions.
- Workspace containment, traversal/link rejection, UTF-8 text and size limits.
- Optional fixed local task/event hooks; request data cannot specify commands.
- OpenAPI/Swagger, environment example, setup/run guide, and offline API tests.

See the repository [README](../README.md) for configuration and run instructions.
`tests/test_m3_api.py` contains offline tests; run them locally with `python -m pytest`.
