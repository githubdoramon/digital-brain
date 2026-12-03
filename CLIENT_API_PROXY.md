# Client API Proxy Notes

The backend is not directly exposed to the internet. Client apps must call API routes
through the frontend proxy layer, which rewrites paths to the orchestrator service.

## Mobile

All mobile requests must start with `/mobile` so the proxy can route them.

Examples:

- `/mobile/my-day` (Android widget agenda, review count and overdue tasks)
- `/mobile/ask`
- `/mobile/ask/stream`
- `/mobile/threads`
- `/mobile/threads/{id}`
- `/mobile/knowledge/*` (knowledge, corrections, summaries and learning progress)
- `/mobile/rules/*` (explicit user instructions)
- `/mobile/intelligence/*` (projects, source evidence and analysis status)
- `/mobile/commands/event/confirm`
- `/mobile/glasses/commands` (fixed gate intents; no transcript or LLM)
- `/mobile/speech/transcribe` (foreground chat dictation; shared GPU speech provider)
- `/mobile/glasses/transcribe` (completed opted-in wake audio; GPU-only recognition)
- `/mobile/glasses/speech-eval/*` (explicit replay experiments; authenticated bounded audio)

If a new backend endpoint is added for mobile usage, make sure the client calls it
with the `/mobile` prefix and the proxy middleware routes it to the backend. And make sure the backend can handle this route as well (for example, by responding to both `/api_endpoint` and `/mobile/api_endpoint`)

## Web

Web requests go through the Next.js API proxy (`/api/orchestrator`). The `api` helper
in `frontend/web/src/lib/api.ts` already handles this base path.

When adding new endpoints for web usage, ensure they are routed through the same
proxy so the browser never calls the backend directly.

Web-only session requests normally do not send a bearer token from the browser.
If a web screen calls an endpoint that also supports bearer-token clients, add the
`/api/orchestrator/...` path to the middleware hybrid auth prefixes so the
NextAuth session can pass middleware and the proxy route can attach the backend
authorization header.

WhatsApp, Telegram, and Teams management live on web System → Messengers and use `/messaging/*`
through the authenticated frontend proxy (hybrid session/bearer authentication).
The `provider=whatsapp|telegram|teams` query parameter scopes management calls; requests
without it default to WhatsApp. `POST /messaging/telegram/password` accepts only an
authenticated, transient two-step-verification challenge/password.
Mobile consumes message knowledge through normal search and contact flows. Saved
contact pages also manage WhatsApp, Telegram, and Teams identity links through
`GET /mobile/messaging/identities` and
`PUT /mobile/messaging/identities/{identity_id}/contact`. Both retain the same
authenticated owner/provider checks as the web routes. Identity listing supports
`contact_id`, `q`, `limit` (1–500) and `offset`; search matches names, usernames,
phone numbers and provider identifiers. Mobile sends `expected_contact_id`
(including explicit null for an unlinked identity) so concurrent link changes
return 409 rather than overwriting a stale association.

## External LLM clients (Anarlog)

The public frontend exposes `/llm/v1/models` (GET) and
`/llm/v1/chat/completions` (POST), forwarding only those operations to the
private orchestrator. `/api/llm/v1` is also accepted. This is stateless inference:
no Digital Brain memories, tools, prompt additions, or conversation persistence.

Set `LLM_PROXY_TOKEN` in the backend environment to a dedicated random secret
(for example, `openssl rand -hex 32`); empty disables both endpoints. Rotate it
by replacing the value and restarting the orchestrator. It authorizes inference
only and is distinct from Google login, internal service, and upstream LLM keys.
The frontend forwards this Bearer token; it never substitutes a service credential.

In Anarlog choose **Custom**, set the base URL to
`https://brain.example/llm/v1`, and enter that token as the API key. Model discovery
lists only configured `LLM_CHAT_MODEL_FAST`, `LLM_CHAT_MODEL_SMART`, and optional
`LLM_CHAT_MODEL_VISION` values. The provider must support the OpenAI-compatible
chat-completions API, including SSE when `stream` is true.

Requests are limited to 2 MiB, one completion, and 16,384 output tokens (the
output limit is supplied when omitted). Up to two inference requests run at once
per orchestrator process; excess requests return 429 with Retry-After. They also
participate in shared foreground LLM admission. Streaming is forwarded without
buffering; cancellation closes upstream HTTP resources and releases capacity.
Keep reverse-proxy buffering disabled and its read timeout long enough for
inference (up to 900 seconds). Provider errors are sanitized. Request and response
contents and credentials are not logged by this gateway.
