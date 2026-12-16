# Milestone 5 plan: model gateway and first assistants

## Scope and done criteria

Add one LangChain Core provider gateway and LangGraph assistant flow to the
existing M1–M4 project. Persist model metadata, gateway retry/fallback policy,
request-attempt usage/cost, and a user profile with Alembic. Keep provider key
values in environment variables only. Deliver an editable model registry and
provider listing, guarded default-model changes, configurable retries and
fallbacks, distinct exhausted-fallback errors, usage totals, conversation
storage, and general/personalized/calendar/task assistants. Calendar and task
changes must pass through the existing M3 services.

Done means the offline tests prove retry/fallback order, exhaustion details,
model availability and cost/strength warnings, per-attempt token/cost math and
totals, provider key redaction, conversation continuity, and service-backed
assistant actions. Tests use an injected fake provider and make no live model
calls.

## Risks and assumptions

- Provider requests use the OpenAI-compatible Chat Completions wire format; the
  configured base URL selects hosted or local compatible servers.
- Token counts from provider usage are authoritative. If absent on a failed
  response, input tokens are estimated at roughly four characters per token.
- Cost prices are USD per 1,000 tokens. The configured registry is the price
  source; changed provider pricing must be reflected by the user.
- Conversation content and per-attempt inputs/outputs are stored locally in
  SQLite because the deliverable requires history and cost attribution. They
  are not written to logs. API keys are never persisted or returned.
- Calendar/task tool calls are restricted to fixed allowlisted service methods.
  Rich confirmation policies and prompt-injection defenses belong to M8.
- No seed `conversations/`, `profile/`, or feedback dataset was present, so
  tests use temporary records instead of fabricated seed data.

## Verification

Run `python -m pytest`. M5 tests inject a fake provider and cover fallback,
retry, exhaustion, model-default warnings, exact cost totals, key secrecy,
conversation persistence and a task action through the M3 service.
