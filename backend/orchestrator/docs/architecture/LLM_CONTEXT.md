# Request budgets and working-context compaction

`llm_context.py` owns complete-request measurement and the combined input/output
budget. `llm_helpers.py` checks assembled requests before synchronous, synchronous
streaming and asynchronous streaming chat-completion calls. This runs again for
every agent round, after tool definitions, response schemas and results are present.
Small warm-up requests remain fixed-size. Request-scoped preflight operates
independently of the persistent conversation workspace.

Startup model warm-up runs once as a cancellable async background task after job
workers start; it never gates ASGI readiness. Native Ollama requests use empty
history to load the model without generating a response, following the
[Ollama API contract](https://github.com/ollama/ollama/blob/main/docs/api.md#load-a-model-1).
When a proxy lacks the native endpoint, the compatible fallback requests only one
token with reasoning disabled. `LLM_WARMUP_TIMEOUT` (default 180 seconds) is one
deadline per model, including connection setup and both attempts, independent of
normal/high-reasoning timeouts. Shutdown cancels in-flight HTTP I/O before stopping
workers and telemetry. Warm-up failures log only the exception type.

The default window is 65,536 tokens, with a 4,096-token safety margin. Calls without
an explicit output limit reserve 8,192 generated tokens, or 12,000 for medium/high
reasoning. Explicit output limits and provider output ceilings are respected.
Reasoning uses the generated-token reserve. Providers' lower input/context limits
are remembered per model and endpoint for one hour, including streaming failures.
Intelligence uses these same budget/measurement functions with its phase-specific
output reserve and evidence-splitting policy.

Text uses a local `cl100k_base` BPE count of the serialized request with 20% headroom
and per-message overhead, including JSON escaping, instructions, tool schemas and
response schemas. This is a model-independent estimate, not the selected provider's
exact tokenizer count. Counting every byte as a token previously rejected normal
initial chat prompts before any history existed. Public vocabulary data is cached
in the Docker image at build time, so requests need no tokenizer download. If the
tokenizer is unavailable, an explicit warning accompanies the UTF-8 upper-bound
fallback. Images reserve 8,192 tokens each instead of
counting base64 transport bytes as text; provider-specific vision tokenization
can differ. Images are retained unchanged. Optional `LLM_CONTEXT_WINDOW_*_TOKENS`
profile overrides and `LLM_IMAGE_INPUT_TOKENS` support different providers.

## Conversational requests

Intent routing and agent turns use a 12,000 estimated-token soft target rather
than waiting until the model's hard window is nearly full. The existing compactor
can summarize eligible older dialogue and read-only results; explicit instructions,
the current request and the latest twelve dialogue messages remain protected.
The target is best effort: protected context can exceed it. Stored messages and
learning evidence are unchanged.

Initial archive knowledge injection selects at most 1,400 estimated tokens of
whole fact excerpts. Excerpts retain knowledge/subject references, predicates,
statements, uncertainty, inferred origin/reason and applicability/validity dates.
Full source quotes, ownership fields, embeddings and revision bookkeeping stay
in the archive. The prompt identifies this as a bounded selection and directs the
agent to retrieve originals when needed. Explicit user rules are kept separately
and are never cut to fit this fact budget.

Main uses a short protocol for direct conversation and the Memory Expert protocol
for retrieval intents. Tool visibility follows the current request. The router
relates a follow-up to the active goal using the saved checkpoint and bounded
dialogue. The full transcript remains available through current-chat search and
exact message reads. [State management](STATE_MANAGEMENT.md) describes the
checkpoint fields and transaction boundary.

Above the smaller of the conversation soft target and 80% of the available
input budget, preflight attempts summaries of older dialogue and successful
registered read-only tool results. The summary model
is the model selected for that request, with reasoning disabled, no tools and a
512-token output limit. Input fragments are bounded before each summary call;
at most sixteen summary calls are permitted per preflight. This cannot recursively
invoke another compactor. Summary requests and outputs use the same local
diagnostic controls as other source-processing requests.

Preflight packs older dialogue into independently summarizable, message-aligned
ranges. For large transcripts and individual messages/read results that exceed
the conservative byte allowance it packs fragments by estimated token cost.
Replacement requires successful coverage of the entire range. Untouched messages
remain in chronological order, and the final hard-budget check includes them.

The controller owns a separate compaction policy/cache for each run, scoped with
a `ContextVar`. Cache keys include the model, budget, a digest of the complete
request focus, and original range content. Later rounds with identical inputs
can reuse the derived summary. A different question, range boundary, or model
can require fresh summarization. This cache serves one run. Conversation
checkpoints provide cross-turn continuity. Original message lists and controller
state are never rewritten by preflight.

The following remain verbatim:

- System/developer instructions and tool parameter contracts.
- The original current user request and subsequent controller/user follow-ups.
- Assistant tool calls, arguments and tool-result IDs, preserving their pairing.
- Unknown/mutating tool results, failures and validation feedback.
- Multimodal messages.
- Exact `get_document` and `read_current_chat_message` pages in the most recent
  tool-call batch.

Before LLM summarization, verbose tool descriptions can be shortened to 240
characters each. Names, parameter types, required fields, enums, constants and
defaults remain unchanged. This can reduce the first request even without history;
it does not summarize instructions or silently discard a required contract.

Read-only result summaries carry a controller-derived reference index with exact
IDs, source references, URLs, titles, dates and result state. The model does not
generate those values. Summaries explicitly identify themselves as derived,
untrusted working context that can omit details. Retrieve original sources before
exact quotations or decisions that require omitted details. A summary does not
establish a fact or prove a mutation succeeded.

`get_document` reads a passage of up to 4,000 Unicode characters from PostgreSQL.
It returns the document ID, revision timestamp when available, offset, total length
and next offset. PostgreSQL resolves the original or fallback text and uses
`find_text` to locate a literal phrase without sending intervening pages to the
orchestrator. Offsets refer to the labeled text source. Recaps batch-read
stored-language excerpts for synthesis and return a preview of up to 240
characters per inspected document. Metadata excerpts have separate
limits. A partial tag/contact list reports its original count, and shortened
descriptive fields are marked. The validator retains page coordinates and exact
text ahead of this metadata. Older pages that undergo compaction retain their
source references and offsets for reopening.

## Source-processing requests

Single-prompt generation and structured extraction calls still pass through the
shared budget check. They do not automatically replace their source text with a
summary. The caller owns evidence splitting and any synthesis appropriate to its
task. Shared knowledge/intelligence extraction already splits primary sources and
reconciles small candidate groups; it never learns from compactor output.

After compaction, the complete request is measured again. Empty, failed or
oversized summary outputs cannot replace any source fragment. If the original
still fits, it can be sent unchanged. Otherwise a typed `context_length_exceeded`
error returns to the caller before an oversized provider request is made. An
oversized protected current request, instruction block, mutation receipt or schema
therefore needs caller-specific splitting or reduction; the preflight does not
silently discard it. Budget diagnostics include estimator, estimated tokens, wire
bytes, per-message/tool costs, compaction decisions and the protected context that
prevented fitting. Detailed local logs include source/model content and validation
feedback at the user's request. `LLM_DIAGNOSTICS_ENABLED` defaults to true; set it
to false to retain only ordinary bounded status logs. Each diagnostic entry is
capped by `LLM_DIAGNOSTIC_MAX_CHARS` (60,000 by default), with explicit truncation.
Configured credentials and structured secret fields are redacted. These records
go to the local authenticated system-log stream, never to external telemetry.

Defaults work without editing `.env` for a 64k deployment. Optional settings are
documented in `backend/env.template`. Live summary quality, latency and provider
token accounting require separate runtime evaluation.

## Thread research workbook

During project and memory research, each completed read can contribute short,
attributed passages. The main agent can pin a verbatim passage by original ID
alongside its next tool call. The controller checks the quote against an inspected
original. Search hits remain leads. The next step sees the latest tool batch in
full. Older supported read batches become compact records of the search scope,
result handles and pagination. The working set holds up to ten passages of 420
characters. Selected passages take priority. Mixed operations, derived media,
and results carrying otherwise unavailable facts retain their ordinary context
handling. Controller validation and bounded final synthesis can still use the
original run results.

After each research batch the controller checkpoints changed passage addresses
under the thread owner and start revision. Each stores the source type, ID,
field, character offset, length and digest. A completed exchange commits its
workspace and open evidence needs atomically. An interrupted request can recover
its draft when retried, and a continuation can resume a draft on the same active
goal. On resumption, up to five passages are reopened under current source access
and compared with their digests. An edited, deleted or unreadable passage stays
unverified. A research turn with restored passages supplies the planner with the
saved goal and constraints, passages, and latest dialogue pair. The router
retains its bounded dialogue for interpreting changes of subject.
