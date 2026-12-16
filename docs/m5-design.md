# M5 design

## One gateway

`LangGraph assistant -> ChatPromptTemplate -> shared LLMGateway -> RunnableLambda -> OpenAI-compatible provider`

No assistant calls a provider directly. The registry stores provider label,
model name, base URL, prices, strength, enabled state, and the *name* of an
environment variable containing an optional key. The key value is read for a
request only. Model/provider endpoints expose a configured boolean, never the
environment variable name or value.

## Policy and failure handling

The database config stores default model, same-model retry count and wait,
failure classes eligible for retry, failure classes eligible for fallback,
fallback order, and cost/strength warning thresholds. Calls check enabled and
credential state before use. Each failure is classified (`timeout`,
`rate_limit`, `provider_error`, `invalid_response`, or `credentials`); retry
wait grows exponentially and caps at one minute. `FallbackExhausted` carries
the request ID and every model/classification tried.

## Usage and privacy

Each attempt (successful, failed, retried, or fallback) stores assistant,
request ID, model/provider, input/output text, token counts, calculated USD
cost, status and failure class. A total endpoint sums cost and tokens. Structured
logs contain only request/model/status, counts and cost; no prompts, outputs,
credentials or raw provider errors. Output is scrubbed for configured provider
key values before storage or return.

## Assistants and tools

The general and personalized assistants use the shared prompt graph; the
personalized assistant includes the user's saved profile. Calendar and task
assistants can call only fixed JSON-schema tools. Their operations use existing
`CalendarService` and `TaskService` validation, recurrence/timezone rules and
version checks. M2 messages provide durable conversation history. Assistant
chat writes require an idempotency key; new conversation/message IDs are stable
for that key.

## Provider configuration

Add the credential to `.env` or the process environment, then register a model
with its `api_key_env` variable name. Local compatible servers may omit a key.
Only HTTPS endpoints are accepted for non-loopback hosts; HTTP is limited to
localhost. Configure default, retry and fallback policy through `/docs` or the
versioned `/v1` API.
