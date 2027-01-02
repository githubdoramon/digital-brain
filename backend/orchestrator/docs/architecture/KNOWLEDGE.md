# Shared knowledge

Implemented source contract, 2026-10-20. Migration `0079_shared_knowledge.sql`
extends `intelligence_knowledge`; it does not create a competing fact store.
Deployment, live model quality and native visual acceptance are separate checks.

## Ownership and representation

Every knowledge item, entity label, summary, learning receipt and backfill belongs
to its learner. Referenced contacts, places, events and documents belong to that same account.
Knowledge references canonical contacts, messaging identities, projects, events,
documents and places. New products, devices, software, games, organizations and
topics have owner-scoped lightweight entities. A fact can link several subjects;
for example an observation can link a game, an owned laptop and its user.
New non-person entity labels must appear literally in cited evidence. People
require supplied confirmed contact IDs or provider identities; names alone do not
merge identities. Distinguish a product model from an individually owned item.

`knowledge_references.py` owns contact subject references. A contact ID is opaque:
an ID of `contact:alex` has the existing typed subject reference
`contact:contact:alex`. Stored references and links are preserved. Both model phases
receive explicit `subject_ref` values on contacts/people and `from_ref`/`to_ref` on
relationships; contact-note metadata also supplies `contact_ref`. Models copy these
values verbatim. At controller boundaries an exact supplied opaque contact ID may
resolve to its typed reference when it cannot collide with an already valid canonical
reference. Unknown IDs and names are never guessed. The same normalization applies
before ambiguity checks, knowledge validation and structured contact graph validation.
Task assignees continue to store opaque IDs rather than typed subject references.

Facts preserve category, direct/inferred origin and inference explanation,
importance, evidence, applicability, status, revisions and manual corrections.
Inferred patterns may coexist with supporting experiences. A single disliked
product does not establish a brand-wide preference.

## Instruction authority

Migration 0143 attaches standing instructions to versioned graph claims through
`brain_graph.graph_instructions`. Claims without a grant are soft. Only explicit
owner action or the existing explicit chat alias path can issue a grant. New
instructions have a manual source. Promotion retains the original claim, provenance
and related subjects. The controller checks the displayed text again under the
owner's knowledge lock. Demotion removes the grant. Deletion also withdraws the
claim. Both the normal fact editor and background learning reject changes to a
protected claim. Subject summaries are refreshed on authority changes.

The migration checks each owner's text and ID through the protected view before
commit. It retains `brain.user_facts` as a frozen rollback snapshot. Stop legacy
writers during deployment. A rollback after new edits requires reconciling those
edits first. Legacy aliases without structured names can be completed in About me.
Contradictory alias targets require review and cannot select a default contact.

`prompts/context.py` gives applicable instructions priority independent of relevance.
Ordinary graph requests rank current primary self claims by text and embedding
similarity. Visibility and current premises are checked on up to 24 candidates.
At most six whole excerpts fit in 600 estimated tokens. Missing vectors allow text
matching. The personal SQL read has a 750 ms statement timeout. Archive searches
and briefings can retrieve broader evidence within their separate budget.
Extraction and reconciliation use global instructions and their existing
source-specific context. A name convention applies only to owner speech.
Instructions cannot supply evidence, grant permission or override tool validation.

Run `scripts/graph_instruction_rehearsal.py` with the orchestrator and scripts on
PYTHONPATH against a blank local release fixture, with graph schema brain_graph,
native schema brain and the synthetic installation owner first@example.com.
It exercises migration, both accounts, the authenticated route contract, editing,
protection, both retrieval paths, demotion and deletion.

## Extraction and asynchronous execution

Brain user messages capture private `chat` sources in the exchange transaction.
Ordinary messages queue durable learning jobs. Explicit contact updates and event
commands, including their clarification replies, have a persisted `learning_owner`
and do not enter background extraction or its supporting context. Cancellation and
expired previews do not release their text for automatic execution. Assistant text
is never captured as evidence. The chat callback parses only explicitly stated
deterministic aliases.

All model calls through `llm_helpers` receive a trusted current clock. Request-local
context supplies the client timezone, with UTC fallback. Chat history and source
payloads preserve message timestamps; relative dates belong to the originating
message, not the worker clock. Contact previews and clarification state retain the
original request clock through midnight and process recovery.

`knowledge_jobs` prioritizes new chat with bounded historical turns. It uses the same
`intelligence_model.analyze` and controller `_save_knowledge` as scheduled analysis.
Per-part receipts, leases, checked source revisions, transactional effects and
bounded retries survive restarts. Neighbor retrieval is bounded. All model calls
use `llm_helpers`. Detailed local diagnostic logs now include analysis/source IDs,
source text, model results, validation details and targeted repair feedback. They
are enabled by default at the user's request, bounded, credential-redacted and
excluded from telemetry. See [LLM_CONTEXT.md](LLM_CONTEXT.md).

Migration `0081_learning_reliability.sql` requeues previously failed learning and
paused intelligence parts once, without resetting successful receipts or ambiguous
identity deferrals. The authenticated knowledge retry endpoint can also requeue
learning, retained validation failures and failed summaries for its owner. Content
validation failures pause after three attempts and retain their evidence. Provider
outages defer work without spending that source-part validation budget; requests
from historical learning, scheduled intelligence and summaries share the admission
policy in [LLM_ADMISSION.md](LLM_ADMISSION.md).

Knowledge learning checks source eligibility before consulting LLM admission.
Batches containing only stale, deleted, excluded or empty evidence commit their
normal completion receipts without waiting for provider capacity, and log
`[knowledge] skipped_sources_drained`. Eligible batches still obey admission;
contention releases their leases and defers them without consuming retry attempts.

Intelligence uses two bounded phases. Extraction receives primary source text and
compact identity/entity hints; it does not receive archive facts, task lists,
proposal histories or unrelated documents. Reconciliation retrieves matching records
together for up to the existing 20-finding limit and receives only cited excerpts,
retaining original source refs and span indices. It cannot cite omitted excerpts.
The shared token preflight still applies; an oversized reconciliation recursively
splits its candidate group without repeating extraction. Routine non-empty batches
therefore use one extraction and one reconciliation rather than a call per three
findings. Reasoning settings are unchanged.
Both phases use explicit field projections: embeddings, evidence histories, source
snapshots, raw metadata and manual contact Notes never enter retrieved prompt context.
Controller validation still uses complete original records, including correction,
deletion and task-override protections.

Budget calculation and request measurement are shared with the global LLM preflight
in [LLM_CONTEXT.md](LLM_CONTEXT.md). Knowledge keeps its source-preserving splitting
policy; conversational working summaries are never extraction evidence.

`KNOWLEDGE_CONTEXT_WINDOW_TOKENS` defaults to a combined 65,536-token window.
Generated output and reasoning reserve up to 20,000 tokens, with another 4,096-token
margin (`KNOWLEDGE_CONTEXT_MARGIN_TOKENS`), leaving at most 41,440 estimated input
tokens. A local BPE estimate with 20% headroom includes both messages, instructions,
JSON escaping and the response schema. Vocabulary data is cached at image build
time; no runtime tokenizer network request is needed. Lower input/context limits reported by
the provider override the defaults per model/provider for one hour; a smaller
budget that successfully repairs a rejection is also reused. Optional lower provider
output caps are respected when reserving the window. Logs contain phase, counts,
estimated input, input budget and output reserve, never prompt text.

JSON requests reject `finish_reason=length` before parsing or balanced-JSON repair,
including responses collected from SSE. Truncated findings never reach controller
validation or commit. `output_exhausted` is distinct from schema/evidence errors
and provider outages. Extraction/reconciliation retries the affected request once
with concise JSON instructions and a smaller optional-context budget. Continued
exhaustion splits primary source groups or reconciliation candidate groups;
reconciliation splits retain extracted candidates and never restart extraction.
Single unsplittable failures remain failures with no success receipt. Retry and
split logs include stage, reason, counts and budgets; reasoning effort is unchanged.
A larger output reserve helps legitimate answers, but does not cure provider
repetition/whitespace loops; no partial result is salvaged from those responses.

Primary source text is never truncated to fit. Oversized primary batches split while
retaining nearby clarification as supporting evidence. Chat learning reads the
nearest three earlier/later messages by source time and source ID, with at most
1,500 characters per ordinary neighbor. A claim review keeps its cited and triggering
chunks in full. In both paths, those messages keep their own independent full learning jobs. Supporting
messages can clarify a primary assertion but cannot independently create findings
for that job. A rejection reduces optional context before retrying/splitting; an
individual unsplittable input retains its failure instead of receiving a success
receipt. Migration `0082_intelligence_context_recovery.sql` requeues retained
context-limit failures once, leaving other paused failures and successful receipts
unchanged. No `.env` update is needed for the default 64k deployment.

Raw source payload internals are not duplicated into model metadata. Sources expose an ordered array
of exact text spans, without duplicating the source text. Models can select a span
index and the controller copies its original text into the saved evidence, avoiding
quote transcription errors. Exact quote validation runs before reconciliation,
and rejected evidence gets one repair attempt with detailed field/citation feedback;
the controller never accepts paraphrased or fabricated supporting quotes.

An exact excerpt plus its correct span index is accepted together. Reconciliation
retains resolved subject references and restores uniquely bound new-entity
declarations from extraction when the model omits them; changed or conflicting
bindings still fail validation. Unreferenced entity declarations are neither saved
nor allowed to invalidate an otherwise supported fact. Failed repairs carry the
actual rejected ref/citation, allowed values and relevant source span into one
bounded repair attempt. Persisted error codes remain static.

Migration `0083_learning_validation_recovery.sql` retries only retained
`invalid_subject`/`invalid_evidence` failures. It preserves successful receipts,
active leases, ambiguous-identity deferrals and manual corrections. Chat learning
logs committed effects after the transaction, including protected or stale-source
skips; recovered jobs clear their previous error and lease token.

The shared transport keeps allow-listed rejection categories and bounded numeric
output limits for persistent status and telemetry. Detailed local diagnostics also
show model content, provider rejection bodies and controller values. JSON calls can adapt
once per reported output limit or unsupported schema format, and remember those
constraints for one hour per provider/model. Unknown HTTP 400s are not retried
unchanged. Strict schema normalization preserves local controller validation when
a provider requires the simpler JSON-object response format.

Model read timeouts default to 180 seconds; medium reasoning has a configurable
300-second floor and high/xhigh a 900-second floor, across synchronous and streaming
transports (`LLM_TIMEOUT`, `LLM_REASONING_TIMEOUT`,
`LLM_HIGH_REASONING_TIMEOUT`). Explicit longer timeouts remain longer. Optional
`LLM_MAX_OUTPUT_TOKENS` caps output for known provider limits, including reasoning.
Extraction requests up to `KNOWLEDGE_MAX_OUTPUT_TOKENS` (20,000 by default).
Learning, summary and historical workers use shared two-minute leases, renewed by
an independent thread every 20 seconds, including during long reasoning requests.
Abandoned work becomes eligible again after at most two minutes. Polling
(10 seconds for learning, 30 seconds for intelligence) and already active work
can delay the next claim. Token and
expiry checks reject late writes from an earlier owner. Learning renewals cover
inference through the transaction that commits findings and per-part receipts.
There is no startup reset of other servers' live leases. On the first deployment,
leases left by the older version may still need their original 15-minute expiry;
subsequent claims and renewals use the shorter policy. No environment changes or
schema migration are required.

Historical chat/message learning claims up to 12 eligible parts from the same
owner, source kind and conversation, with a 16,000-character primary-source budget.
Known source timestamps keep each batch within 24 hours of its first message.
Other source kinds and current chat learning retain individual claims. Each batch
counts as one fairness turn. Primary parts retain their complete source chunk;
at most six deduplicated neighboring parts provide supporting context. The shared
extractor still enforces its model input budget and knowledge-only permissions.
Every claimed part has its own receipt and retry budget. Each unresolved claim has its own wait.
All claimed leases are checked before applying findings atomically: losing one
lease discards the whole result for safe retry, while extraction failure advances
no receipt. A successful batch can commit clear facts while individual claims
wait for clarification. Completed, delayed, exhausted and deferred parts are never
consumed as new primary work. Start/completion logs include batch part counts,
reclaimed part counts and bounded source sizes; worker status exposes lease,
heartbeat and batch limits.

External messages/events/documents retain their 05:00/19:00 Europe/Lisbon scheduled
analysis and existing task/project proposal and completion contracts. Contact notes
are evidence, not an append target for learned facts. Event enrichment sends source
evidence to shared learning. Previously
pending profession and relationship proposals remain reviewable; accepting a
profession writes knowledge. New event/contact enrichment queues the shared learner
instead of independently inferring a second set of relationship proposals. Confirmed
contact commands preserve the original user text and confirmed contact references
as private evidence, never a generated proposal or summary as evidence. Contact
confirmation no longer queues contact enrichment for a second extraction pass.
Instead, `contact_command_knowledge.py` records the approved effects and directly
writes evidence-linked birthday, profession, relationship, place and additional
reviewed knowledge, refreshing the usual summary/indexing state. An immutable
per-preview receipt prevents duplicate knowledge writes. Reviewed edits remain in
the private receipt alongside the original evidence. Additional contact facts are
extracted in the initial command call, require exact user quotes and resolved
identities, and appear in the same preview; unsupported quotes are discarded.

The router's `contact_update` intent enters the same registry handler and
preview/clarification/confirmation flow as `/contact`. Lookup questions and ordinary
factual statements retain their existing paths. Migration 0088 recovers ownership
from persisted command metadata, revokes competing learning leases and excludes
owned evidence from historical reseeding and progress. It does not reverse changes
applied before the migration.

### Structured contact changes

Migration `0080_learned_contact_changes.sql` adds the shared `contact_change`
extraction output: named people, birthday updates and reciprocal relationships.
Chat, contact-note, scheduled external-source and historical learning all use
`contact_learning.py`. A connected change commits contacts, relationships, linked
knowledge and its durable decision receipt in one transaction. Contacts retain
their account ownership. Knowledge and decision receipts are private
to the learner. Learned details never append to manual Notes.

High-confidence current changes apply automatically when controller identity checks
succeed and existing birthdays/relationships do not conflict. Supported inferences
retain their inferred label and explanation. A source-quoted full name on a proposed
new person reuses a single matching contact across display names and aliases, ignoring
case and extra spaces. Existing pending questions use the same check against the
original candidates. Conflicting relationship evidence, multiple matches or incomplete
candidate searches keep the choice open. A confirmed source identity or an existing
parent/child relationship can resolve a first name. A saved display name copied from
an existing contact is insufficient evidence by itself. Possible duplicates, uncertain evidence and
conflicts become contact changes in Proposed items, with source inspection and
explicit existing-person/new-contact choices where needed. Review acceptance checks
the source revision and selected contact snapshots again. The controller writes
through the existing contact relationship helper; the extractor receives no general
write or execution tool. Explicit `/contact` command confirmation remains unchanged.

Recurring birthdays preserve unknown years: the API accepts `--MM-DD` alongside
full `YYYY-MM-DD` dates. Partial birthdays occupy dedicated month/day columns and
appear in normal birthday reminders. A partial observation cannot erase an already
known matching birth year. Birthday-party dates do not establish birth dates.
Applying a graph change writes evidence-linked birthday and relationship knowledge
so summaries and retrieval see the same information as the structured contacts.
Contact changes also wake deferred learning for their supporting sources. A worker
that creates a contact retries its own deferred facts once with fresh contact context;
an unchanged replay does not repeat that wakeup. Further facts about that person can
therefore attach without waiting for a new user message.

### Claim review and recovery in 0134

Migration 0134 requeues previously deferred, learnable, nonduplicate parts once.
The existing age, on-demand, fairness, lease and knowledge-only rules still apply.
Successful receipts and failed work stay untouched. Each blocked durable assertion
gets a private `knowledge_waits` row with its original source part, tentative
statement, missing clarification, reason, candidate contacts and supporting refs.
A source receipt remains deferred while it has unanswered claims and no new signal.
An empty extraction creates no wait. Generated questions never serve as evidence.

The worker checks the three nearest turns on each side within two days before and
seven days after the assertion, plus direct graph replies beyond that neighborhood
and revisions of the original record. Accepted facts about candidate contacts,
including through a linked identity, can supply evidence from other conversations
or sources. Contact notes, confirmed contact IDs and identity changes also prompt
review. Without a known link, the worker cannot connect arbitrary mentions across
sources. It never uses a shared contact alone as proof.

When a shared contact is the only signal, one short relevance check compares
up to four source parts with up to 16 open questions for the same owner.
The worker reuses answers only for unchanged questions and matching source
parts. An unrelated answer consumes that signal and leaves the question open.
Uncertainty, malformed output and output exhaustion fall back to full review.
Replies, nearby turns, revisions and identity changes bypass this check.
The screen cannot resolve a question or write a fact.

One review handles one claim. It includes up to four triggering source parts,
retains additional signals and rechecks ownership and current evidence. A new
source clarification must be cited alongside the original assertion. A resolved
claim closes only after the validated finding commits. An explicit unsupported
decision retires that question, and stale originals retire their waits. A still
ambiguous claim retains its dependencies and seen references. Other claims on
the same receipt keep their own signals. Progress exposes claim totals and
signalled counts by reason in `knowledge_waits`. Worker logs report
`claims_deferred`, `claim_matches` and `claim_review`. Detailed local learning
diagnostics include the question and trigger refs when enabled.

### Reviewing identity questions in the app

Migration 0142 adds a review deadline, an optional answer and a one-time
identity recheck flag to each saved question. Knowledge → Questions for you
uses the authenticated mobile proxy at `/mobile/knowledge/questions`. The
collapsed card requests counts only. Opening it retrieves one question and
a source excerpt after a current-source check. The counts cover deferred
receipts without outstanding signals. They can differ from progress, which
includes questions being rechecked and archived questions. Consecutive
questions from the same source part share navigation. Each answer receipt
belongs to one assertion. Migration 0152 can reuse the identity of the
same grounded occurrence. Similar question wording is insufficient.

POST locks the receipt and question, compares the displayed revision, rechecks
access to the source and verifies the selected contact ID and displayed name
under the same account. An answer queues a knowledge-only review with the
original source. The chosen person is an identity constraint. A saved fact
still needs independently validated evidence citing the primary revision,
and must refer to the selected contact or their verified author identity.
An incoming original message can identify its speaker but cannot identify a
third party by itself. A meeting finding involving a shared first name should
cite the identifying span alongside the fact. A weak contact match still
passes through relevance screening.

New questions move to Archived after 90 days. Existing questions use the last
check recorded at migration because creation time was unavailable. Routine
rechecks do not extend this deadline. Archive pauses automatic reviews and
retains the evidence and deferred receipt. Restore or an explicit answer
starts a fresh 90-day window. An already submitted answer remains actionable.

The age of an open question is independent of the age of its evidence.
A signalled receipt can run after the source passes the history horizon.
This exception is scoped to the owner, source and part. Ordinary ingestion
and neighboring parts keep the normal horizon. Progress uses the same rule.
Migration 0145 nominates open, unanswered ambiguous message and event questions
and other ambiguous questions with empty candidate lists for one recheck.
The worker schedules up to four per owner per sweep. Source visibility,
existing signals, leases and paused failures remain protected. To verify recovery, compare open and archived
counts with claim review outcomes, especially identity_review and
user_confirmation. Inspect unsupported and waiting outcomes separately
from committed facts.

Migration 0146 schedules one review for all three kinds of open identity
questions. A pending contact can already exist, and a known original speaker
can support a first-person fact even without a contact. Preserve active
leases, user answers, archived questions and outstanding signals. Once the
worker drains ordinary work it can refill up to four reviews per owner
without waiting for another full archive sweep. A refill uses the same
receipt, per-owner scheduling and foreground admission checks. A question
that remains unresolved needs a new signal before another automatic review.
A paused model or an empty refill retains the ordinary idle poll interval.
After a successful turn the knowledge worker can immediately claim again.
Every turn still goes through receipt selection, fairness and model admission.

## Summaries, retrieval and deletion

Summaries derive from active subject-linked knowledge. Changes invalidate summaries;
rapid changes coalesce. Historical changes retain a persistent first-dirty timestamp
and become eligible for one refresh after 15 minutes, even when more historical
facts keep arriving. A current change removes this historical delay and uses the
normal short debounce. Admission/cooldown can delay actual model execution; the
15-minute bound is eligibility, not a completion promise. Publish compares the captured version against the current
version, preventing stale in-flight output after corrections/deletion/relinking.
Summary claims also carry a renewable lease token, preventing concurrent workers
from processing the same subject. Malformed, empty or reasoning-only responses get
one schema-focused retry at low reasoning; failures retain a static reason and a
five-minute delay. Completion logs distinguish published output from stale output
discarded after a concurrent change.
Before publishing, the worker takes shared locks on the exact input set in
node order with `SKIP LOCKED`. Any busy input defers the entire publication
for ten seconds. `summary_basis_busy` reports requested and skipped counts.
Missing inputs count as a changed basis. The canonical graph validator still
checks the complete manifest before publication, including on retries.
Generated summaries are never sources for extraction. Known validity expiry moves
current facts to historical and schedules a refreshed summary.

Shared retrieval combines lexical relevance, linked entity labels and cosine
similarity over asynchronously indexed embeddings. Missing embeddings leave lexical
search available. Chat, briefing context, contact role/company discovery, About me
and Knowledge use the same owner-scoped records. About me filters out individual
experiences/observations/compatibility/decisions; its instructions remain separately
manageable. Entity/person pages expose sources, inferred status, correction and deletion.

Deleting knowledge retains a private revision/deletion boundary. The same old
supporting evidence cannot recreate the canonical claim. Genuinely newer evidence
can relearn it; historical imports do not acquire new event dates. Corrections
remain manually protected. Semantic reconciliation is model-assisted, not a proof
that arbitrary paraphrases will always deduplicate perfectly.

## Migration and historical revisit

The SQL migration imports current soft user facts with stable IDs, exact text,
category, importance, timestamps and source-thread links. The source is explicitly
a legacy record, not an invented original message quote. Hard rules are preserved.
Existing archive knowledge/evidence/revisions and proposal decisions remain intact.
Contact note text remains unchanged; derived summaries are stored separately.

On first worker activation for an authorized owner, a versioned seeding transaction
queues all retained eligible Brain chats, external messages, events, documents,
notes and imported legacy facts for a knowledge-only revisit. Existing source
exclusions/deletions are checked again before committing. Source/part uniqueness and bounded 500-part enqueue batches
make seeding repeatable without a commit-order-sensitive ID cursor; claims follow
the fair turn policy below. No historical
tasks, actions or automatic task completion are produced by this pass. Original
scheduled processing receipts are not reset.

Migration `0085_learning_fairness_note_dedup.sql` excludes consecutive contact-note
snapshots that differ only in capture time. `duplicate_of_source_id` points to the
first snapshot in each unchanged episode. Original snapshots, timestamps, fingerprints,
evidence links, manual corrections, completed receipts and active leases remain intact.
Duplicate work is omitted from seeding, claiming, retries and coverage; it is not
reported as newly processed. An actual A → B → A content change retains three
episodes. Title/identity metadata changes also retain new observations. Future no-op
contact saves compare the semantic note payload before creating a source, including
legacy seeds with an unknown original date. Existing duplicate evidence remains valid.
Only retained reference-format failures are requeued, not ambiguity deferrals or
successful receipts.

The canonical knowledge learner uses `learning_fairness.py`: while ongoing and
historical work remain eligible, history receives a turn after at most two current
claims. Counters and timestamps persist per owner under the scheduling-row lock.
When one lane is ready it can use every turn; retry delays and paused parts remain
respected. Knowledge claims bounded conversation batches; scheduled intelligence
handles at most one model batch per turn. Owners rotate by last claim time.
These are bounded turns, not equal wall-clock duration; active model work completes
before yielding. Shared process-local admission also rotates waiting learning,
intelligence and summary workflows, prioritizes foreground requests and reserves
background opportunities during continuous foreground traffic.

Knowledge and summary workers prepare the next request outside the admission
queue. A prepared request can wait in memory for up to 60 seconds with a live
job lease. A release wakes waiting requests. Every 250 ms they also check
priority, expiring workers and shutdown. Deferrals clear the prepared turn.
The local prepared_request event separates preparation from queue time. Embedding indexing
runs on a separate worker so a slow graph scan or embedding request cannot hold
up the next summary turn. The learning observer records `summary_candidate`
and graph `index_candidate` timings separately.

Migration `0086_learning_efficiency.sql` makes `knowledge_learning` the sole owner
of the historical knowledge pass. Historical intelligence runs are retired and their
lease tokens revoked. Successful archive receipts populate the canonical journal;
already done parts, clarification waits and newer reconsideration requests remain
intact. Genuine outstanding validation failures retain their retry state; exhausted
provider-outage failures become eligible again. Facts, source snapshots, manual edits
and evidence links are not rewritten. Old journals remain as audit data. Late old-dated
imports enter the canonical seeder, so they cannot disappear behind the old activation
cutoff. Scheduled intelligence continues current-source task/project analysis and
its completion review. The API retains an explicitly retired empty historical
intelligence lane for existing clients; the app hides it. Canonical history coverage
and catch-up come from the knowledge learner.

Migration 0080 requeues previously completed shared-learning parts once so retained
evidence also receives contact structuring. Here knowledge-only includes contact
details and relationships; it continues to exclude historical task/project creation,
task changes and completion. Existing automatic/review decision receipts suppress
replayed graph changes, including dismissed unchanged suggestions.

Legacy facts may acquire proper subject links during revisit. Unknown original
applicability/provenance remains unknown. Old overwritten/deleted user-fact versions
were not retained and cannot be reconstructed reliably; backfill can rediscover a
previously deleted statement from retained history.

### Progress and activity

`GET /mobile/knowledge/progress` retains its flat durable job-state counts and adds
`details`, produced by the shared read-only `learning_progress.snapshot`. The existing
authenticated frontend `/api/mobile/*` proxy carries every client call. The app's
Knowledge screen refreshes this snapshot every 15 seconds while focused.

The snapshot separates ongoing knowledge learning, the all-source historical revisit,
historical external intelligence, scheduled external intelligence, subject summaries,
and fact indexing. Each extraction path has its own source-part coverage; these are
independent passes and must not be added into a unique-source total. Historical
coverage includes explicitly historical work and sources whose original or ingestion
date precedes activation, even when their durable queue flag prioritizes them as
ongoing. Active items also expose that queue flag; reporting does not change execution
order or action permissions. Source and ingestion dates are reported separately. Coverage is of retained
source snapshots, not a claim that a messaging provider supplied its complete archive.

Learning coverage includes eligible parts not yet queued by the 500-part seeder.
Counts distinguish ready, actively leased, delayed, automatic retry, paused after
exhausted attempts, and waiting for clarification. Expired running leases count as
ready for recovery rather than active. Intelligence reports active runs separately
from source parts, with latest-run cutoff/status, elapsed time and current leases.
Its coverage includes eligible late imports beyond a previous run's cutoff, so a
previously succeeded run cannot hide new backlog. Summary debounce waits are separate
from errors. Indexing reports facts still waiting for embeddings; lexical retrieval
is already available.

`history_caught_up` requires initialized source seeding and no remaining work or active
run in either historical path. Paused, retrying or ambiguous parts prevent that state.
This concerns extraction coverage; summaries and indexing have separate progress.
Migration `0084_learning_progress.sql` adds activity/success timestamps without
inventing completion times for old receipts or requeuing successful work.

A third, independent `knowledge-progress` observer thread logs `[learning] progress`
immediately on startup and every 15 minutes, even while extraction/summarization is
blocked in a long model call. One header records snapshot time, process-local worker
liveness, cutoffs and historical catch-up state; individual lane lines record counts,
active refs, elapsed time, oldest waiting dates, next retry and last successful commit.
The header also reports durable fairness counters and `last_history_claimed_at` for
each extractor, plus `ignored_note_versions` for retained redundant snapshots.
Snapshots use one read-only repeatable-read database transaction. They contain no
source bodies or model output and are not exported as telemetry. Learning, summary
and intelligence start logs identify work before the model request begins. The
observer uses the same shutdown signal as the knowledge workers.

Failed parts retry up to three times; `POST /mobile/knowledge/retry` resets that owner's
failed-part budget and requeues retained intelligence/summary failures. Deferred
identity work waits for new context; retrying does not invent an identity.

Knowledge has one API: `/mobile/knowledge` (listing, correction, deletion and subject
summaries). About me can request `conflicts_only=true`. Instructions use
`GET /mobile/rules`, `POST /mobile/rules` (create or promote a displayed fact),
`PATCH /mobile/rules/{rule_id}`, `POST /mobile/rules/{rule_id}/demote` and
`DELETE /mobile/rules/{rule_id}`. The app's
instruction card uses this contract. The old `/user/facts`, `/mobile/user/facts`
and duplicate `/mobile/intelligence/knowledge` endpoints are removed; there is no
compatibility adapter. Web had no callers of the old fact API. Both clients continue
to use the authenticated frontend proxy. Existing persisted instruction IDs/values
are preserved without rewriting historical evidence.

Both conversational profiles import `KNOWLEDGE_LEARNING_SYSTEM_PROMPT` from
`prompts/system.py`. Shared user context and evidence formatting live in
`prompts/context.py`; the profiles keep their own base prompts and tool protocols.

## Rollout and verification

Before deployment, run backend regressions with disposable PostgreSQL, including
`tests/test_knowledge.py` and `tests/test_intelligence.py`; run mobile TypeScript and
focused ESLint/format checks. Inspect migration preservation and source coverage
before claiming production success. Normal orchestrator startup applies the SQL
migration, starts learning and activates the resumable historical revisit.

Keep an encrypted database backup before deployment. For rollback, stop the new
worker and restore the previous application plus its compatible database snapshot;
do not drop new tables or erase captured source data as a rollback shortcut.
Review anonymized, manually labeled examples with the configured live model before
claiming extraction accuracy. Deterministic fixture tests establish controller,
storage, migration and queue behavior, not real-model quality or device acceptance.


## Readable knowledge prose

Contact, identity and entity references remain stable structured links. They do not
belong in a learned statement or subject summary. Extraction and reconciliation
share concise prose guidance with summarization: use supplied names, preserve
attribution and uncertainty, keep exact quotations only in evidence, and omit
internal IDs and related-record pointers from prose. Controller normalization
removes ID-only annotations and replaces inline references with supplied labels;
unknown people retain a neutral description without inventing an identity.

Read paths return stored text unchanged. The completed one-time prose repair and
its command-line script have been retired. New facts and summaries retain
normalization before persistence; no recurring repair or read-time rewriting is needed.

### Generated document provenance (0095)

App-generated PDFs persist `raw_metadata.evidence_origin=app_generated` before
capture or enhancement. Source snapshots carry that origin. Generated material is
kept searchable but excluded from independent fact/contact/task extraction; the
controller also rejects citations to it. Preparation agendas, questions and
checklists are not evidence that an action occurred.

Migration 0095 marks existing documents with the explicit legacy assistant footer
or the app's default generated-PDF description. It captures their new origin and
requeues failed learning for those documents through the no-model skip path,
preserving completed receipts and active leases. Unknown uploads remain ordinary
evidence; a preparation title alone does not identify an app-generated document.
Older snapshots with the footer are also excluded at extraction. Previously learned
facts are not automatically deleted by this migration.

Output-guard failures retain their exact reason under
`error_details.details.reason` (for example `whitespace_loop`, `trailing_output`,
`response_size`, or `repeated_syntax`), including failures wrapped for durable
batch splitting. The failure inspector exports this field; reasons absent from
older failure records cannot be reconstructed retroactively.

The mobile Knowledge screen retains search, its paginated fact list, and existing
contact-specific navigation. The subject carousel and its entity-list request are
removed; no replacement browsing interface is introduced.

### Durable smaller claims and knowledge-only prompts (0087)

Historical source splitting is now persisted before recursive sub-batches are
computed. Every row in the failed claim receives a smaller `batch_limit`, releases
its token and returns to pending without spending a validation retry. Later claims
respect that limit across restarts and provider deferrals. Each smaller group
validates, commits its findings and advances its own receipts independently; a
later group's failure cannot roll it back or re-claim its completed parts. Supporting
context is still supplied and remains ineligible for independent findings. Singleton
failures retain ordinary bounded retries. Reconciliation candidate splitting stays
within the affected stage and preserves extraction; this is not a persistent cache
of uncommitted model output. Stale/expired tokens cannot change batch boundaries.

Knowledge-only prompts omit task creation/completion instructions and work-only
wire fields; the controller fills their constant inapplicable values before the
same full internal validation. The model can return only knowledge/contact changes.
The common identity, ambiguity, exact-evidence, deletion, manual-change, birthday and
reciprocal relationship rules still apply. Extraction omits unrelated zero-relevance
profiles/entities, retaining source-linked identities/relationships and every literal
name/alias match rather than choosing among ambiguous names. Reconciliation retains
its independent retrieval and controller checks use complete original records.

Prompts explicitly demonstrate the empty result (`findings` and `deferred_claims`),
request one compact object followed by termination, and discourage expanding
acknowledgements into speculative facts. They do not lower reasoning effort or
weaken grounded inference. Instructions alone do not establish why a provider emits
whitespace loops, nor prove live extraction quality; deterministic tests establish
controller protections, stream cancellation and durable recovery, not model accuracy.

### Recent-first automatic scope and older evidence on demand (0089)

Automatic learning now covers the last six calendar months, configurable through
`KNOWLEDGE_HISTORY_MONTHS` (default 6). The source's `sent_at`—message date, event
start, document date, or chat timestamp—determines age; an import timestamp does not
make known old evidence recent. Unknown dates fall back to observation time.
Manual/contact-note sources remain eligible. All original sources, learned facts,
receipts, revisions and paused/deferred states are retained.

Older unprocessed evidence is reported separately as `available_on_demand`, outside
the automatic remaining count. `history_policy` explains the current window; the
`history_caught_up` flag now describes eligible automatic/requested learning, not
complete extraction of the entire archive. The app distinguishes recent coverage
from older searchable material. Active leases can finish normally across a policy
change, and completed old knowledge remains counted and searchable.

Migration 0149 removes exhausted extraction failures only with a completion
for the same owner, source and part. Scheduled extraction requires a successful
`intelligence_processed` receipt. The retired knowledge-only lane requires
`knowledge_learning.status='done'`. A review remains independent. Unused
duplicate note jobs can be removed when their original still exists and they
have no live lease, prior success, demand, wait or answer. All source versions
remain intact. Progress and recorded queue counts separate on-demand work from
pending work and count only live leases as running. Manual recovery respects the
same learning horizon and skips completed extractions.

Authenticated memory search and explicit event/document/message/chat retrieval queue
original selected older evidence for knowledge-only background learning. This is not
learning from the assistant's answer or search snippet. Requests are bounded to five
selected entities and twenty pending parts, resolve the latest owner-accessible source
revision, and skip command-owned, deleted, completed, ambiguous/deferred or exhausted
parts. Repeated retrievals deduplicate against existing demand flags and receipts.
On-demand claims take precedence within their scheduling lane; the existing current/
history fairness and admission limits still apply. Retrieval remains available when
background queueing is unavailable. No new historical task/project actions are enabled.

Sparse conversation batches can now contain up to 48 source parts, configurable with
`KNOWLEDGE_MAX_BATCH_PARTS` (1–48, default 48), while retaining the 16,000-character,
24-hour and full token limits. Existing reduced batch limits below 12 survive migration;
previous full-size defaults rise to 48. Extraction that fills all twenty finding slots
from multiple primary sources is split before reconciliation/commit so a saturated
response cannot silently receipt the rest of that group. Single-source extraction still
has the existing bounded twenty-finding contract. The response permits up to 64
deferred claims. Filling that limit also splits a multi-part batch.

WhatsApp imports already cover roughly six months, so the horizon alone may remove
little messaging work. Review-loop recovery removes repeated calls; larger bounded
episodes amortize prompt overhead. Completion time and live extraction accuracy still
require measurement against the real archive/provider, rather than extrapolating from
synthetic fixtures.

Summary generation disables reasoning. Empty, malformed or exhausted output gets
one smaller retry using the first fact, then a deterministic excerpt preserving
that fact's uncertainty/inferred labels. No partial JSON is accepted. Citations in
extraction/reconciliation use supplied span indices with `quote=null`; the controller
copies the exact selected source text. Spans shorter than eight characters cannot
serve as standalone evidence.

Multi-part evidence validation failures split into smaller durable claims before
spending a part's retry budget. Only isolated single-part failures reach the usual
three-attempt pause. Migration 0090 requeues previously paused `invalid_evidence`
rows with multi-part batch limits at a maximum of twelve parts, preserving other
failure classes, single-part pauses and active leases. This includes the 48-part
batch affected before evidence isolation was implemented.
# Retained learning failures

Migration `0093_learning_failure_isolation.sql` adds bounded, credential-redacted
`error_details` and `failed_at` to both learning queues, plus per-source scheduled
retry batch limits. Multi-source validation/output failures split durably before
spending individual retry budgets. Single-source failures still pause after three
attempts; validation is never bypassed. Current-source checks apply on every retry,
so stale/deleted snapshots drain without re-extracting them. Cancellation titles
do not cause rich meeting notes to be discarded.

The migration retries existing paused schema, evidence, contact-change and output
exhaustion failures as single-source work. Completed receipts and active knowledge
leases are preserved; retired scheduled-history work is not revived. Previous
error codes remain, but original rejection details cannot be reconstructed.
Scheduled recovery resumes through the existing covering-run wake-up path.

After deployment, inspect remaining failures without changing data:

```sh
docker compose exec -T orchestrator python scripts/inspect_learning_failures.py \
  --owner YOUR_EMAIL > learning-failures.json
```

The export includes source chunks, retained errors, retry state and batch limits.
It is private diagnostic evidence, never external telemetry. Large rejection
details are capped; successful work is excluded from the export, and scheduled
failure rows are removed when their source receipts commit.

Deferred reconsideration probes newer source versions by owner. Migration 0116 stores
the chat thread or messaging conversation key on each source so PostgreSQL can use
its index under the owner policy.
For identity changes it checks the transition timestamp before resolving the current graph
assignment. Source and identity checks use separate savepoints. A timeout rolls back
only that check. The other check and already queued work can still commit.
The local `deferred_revisit` entry reports elapsed time and parts reopened for each
check, with `None` for a postponed check. Database timings distinguish
`match_wait_evidence`, `queue_signalled_waits` and `revisit_deferred_identities`.

### Summary invalidation in 0124

Claim writes immediately mark their participants for refresh. The delivery
worker follows the changed assertion to dependent claims, so another fact
about the same subject need not invalidate an unrelated summary. Access
and source changes still follow dependencies from the affected node.

A publication stores the PostgreSQL snapshot taken before reading facts.
Delayed deliveries already visible in that snapshot cannot invalidate the
new publication. Concurrent transactions remain eligible, as do summaries
without a snapshot. Publication still checks the lease, version and graph
manifest, and reads still validate the pinned evidence. The worker logs
the delivery count and the actual number of summaries marked for refresh
separately in `summary_invalidation`.


### Knowledge write costs and model limits in 0135

Migration 0135 gathers the previous and current claim participants and their
subject references before resolving visibility. An identity also refreshes its
linked contact. The worker reports checks, application, receipt writes and
database commit separately in `slow_commit` for batches taking at least a second.
Look for `store_claim` and `claim_subject_label` when application dominates.

Knowledge extraction requests low reasoning on the first attempt. The model
policy maps the minimal setting for reviews and retries to low on Muse Glimmer. Scheduled work extraction
keeps medium reasoning. The `output_limit` entry includes the requested budget,
effort, visible and reasoning lengths and provider token counts when available.
Partial output remains unusable.

### Graph dependencies in 0136

The dependency reader loads the active assertion once. It follows direct
participants and citations even when there are no version pins. Only pinned
assertions need the recursive version traversal. Bulk reads reuse the plan and
reevaluate permissions on every statement. The shared link query checks the
assertion and both endpoints before returning a relationship. Claim writes
disable JIT locally. For writes taking at least a second, `slow_claim_write`
records the operation type and the number of related subjects and citations.

### Pipeline timing and identity reviews

For current changes arriving within five minutes of successful summary publication,
invalidate immediately and combine writes until the five minutes have elapsed.
The deadline is relative to publication, so further writes cannot move it.
History retains its first-dirty window and errors retain their retry schedules.
Summary inputs omit citation bodies and vectors while keeping assertion versions
and manifests for validation. The completion log records whether the subject was
published within 15 minutes, history status and the number of version changes.

Embedding selection orders missing or outdated owner keys before checking the
protected graph view one key at a time. Both selection and publication require
current visibility. Publication also requires the same graph version and a
still-missing vector. Compare index_candidate and index_result separately.

For pending questions, prioritize confirmed contacts, competing candidates and
source speakers in bounded retrieval. A sender link establishes authorship only.
The local wait_decision event records the model decision, validation stage and
committed outcome without question text or identifiers. A waiting model decision
differs from a proposed resolution rejected during reconciliation, validation,
citation checks or persistence.

Queued workers check admission every 250 ms in memory while waiting for a turn.
Unqueued workers retain their usual polling interval. The idle.* counters break
down idle time by held session, eligible queue head, foreground priority or
cooldown, and empty queue. Queued seconds overlap requests and other queues.


### Personal names and review outcomes

A single primary source may use a saved account naming convention for an
otherwise ambiguous first name. Eligible sources are user chat, original outgoing
messages and local personal events. Calendar imports, meeting transcripts,
incoming messages and forwarded messages cannot inherit the owner's defaults.
Explicit answers take priority. A unique scoped entity alias can refer to a
contact by first name plus any additional name parts in order. A middle
name, a surname, or both can distinguish people. Every supplied part must
match one spelling. A bare first name cannot abbreviate a longer name.
Contact resolution and learning use the same normalized display names and aliases.
A full spelling and an abbreviated spelling that identify different people
remain ambiguous. Check the owner’s address book independently of the model’s
candidate limit. A multi-part spelling in a citation also applies to other
speakers. Require the exact name tokens in that citation.

Current direct self preferences are supplied as untrusted context. For a
preference or a participant link alone, both stages must select the same
option and contact. For an explicit alias corroborated by the unique live
event participant, the reconciler can omit the option if it retains the same
contact and cites the same primary source. A conflicting choice blocks it.
Reread the convention and event links before accepting the result. Relationships to
a uniquely linked owner help interpret a mention but cannot resolve it alone.

For an open identity question, discover contacts from names in either the
saved statement or primary evidence, visible event participants, original
message authors, reply and thread authors and up to three neighboring
messages on each side within two days. Require the same account and
conversation, current readable messages and live identity assignments.
Outgoing and forwarded messages cannot establish an incoming speaker.
A question uses the bounded evidence speakers and explicit mentions
instead of looking up everyone who ever spoke in the group.

#### Identity evidence at intake

`LLM_CHAT_MODEL_SMART` set to Muse Glimmer enables graph-assisted intake
in both workers and focused review by default. Override with
`KNOWLEDGE_INTAKE_REVIEW=true` or `false`. Other models retain opt-in behavior.
This setting does not enqueue older completed receipts. The independent
`KNOWLEDGE_FOCUSED_REVIEW=true` experiment covers pending claims only.

At intake, attach typed speaker and mention links to each source separately.
Use bounded evidence speakers instead of scanning a group's message history.
Use the same owner-visible contact discovery as review for a single source.
In batches share one directory lookup and keep each message's literal links
local to that part. Rank visible relationships connecting the candidate to
other relevant contacts before applying the 100-row limit. Filter unavailable
endpoints again after fitting each request. Prefer linked reply/thread parents within the knowledge
worker's neighboring evidence budget. Recheck supplied graph links before
committing a finding. If a link changed, defer the batch for fresh analysis.

Insert new unresolved identity questions with a single initial review wake.
The existing claim key prevents duplicate wakes. Keep questions off the
mobile list while the worker is reviewing them. A review of a saved claim
never registers another initial wake. Pending contact creation follows its
own contact signal, and existing owner confirmations take precedence.

#### Focused review

By default the worker retains the existing set of up to eight suggestions and
skips the extra calls. In the experiment, for an unanswered question, first
locate the disputed reference using the
original spans, message direction and the saved statement and missing field.
The intake experiment also supplies up to four linked or neighboring turns
in the same conversation, with at most 600 characters each. Only the primary
can supply the disputed expression. This call receives no proposed contact
list, address book or owner instructions. The saved question may contain a guess.
Validate the returned expression against its exact span and reuse the result on
repair. An ungrounded expression, unusable output or insufficient context budget
leaves the saved suggestions in place. Owner-confirmed answers skip this call.

The controller records a separate reference decision before judging the fact.
It can use an exact linked mention, an owner rule, a source spelling or the
original speaker. A clear first-person reading may have an implicit subject.
The controller needs a known original speaker even then. Matching an expression
or seeing only one candidate does not grant permission to write.

An independent request gets the proposed statement, primary evidence and
context spans. It sees neither the contact list nor the reference decision.
Measure factual support and lasting value separately. A routine request
can have a known recipient and a well-supported claim. A lasting preference
can concern an unknown person. Neither score counts as a saved fact.
Only a reconciled finding with validated citations can be written. A routine,
contradicted or unasserted vote blocks a write even after reconciliation.

Use this hint to prioritize the corresponding speaker, recipient, literal
mention or name matches. Keep other discovered participants separate from
the shortlist. Preserve visible alternatives for contradiction checks. For a
focused review retain relationship edges incident to the candidates, owner
or linked actors. Both extraction and reconciliation receive the role context
and must still establish identity from the original evidence.

For an exact mention or a verified owner naming rule, separate the identity
of the person from support for the proposition. Both passes check that the
person was directly involved and cite the primary assertion. For a literal
token, retain the profiles of all linked participants. Require the exact
disputed token to identify someone in both cited findings. A mere reporter
or bystander does not become an additional subject. When a name is covered
by a unique hard rule, check the author's own wording twice. Quotations,
qualifications, conflicts and uncertainty leave the question open. Verify
the rule against current contacts before writing. A name match alone never
creates a fact.

When a reply or thread provides the context, include direct graph neighbors
of the owner or speakers whose names appear in the supporting turns.
These contacts are context only. For resolutions based on clarification the
two findings must share the original citation and a clarifying turn.
Recheck visible parent links before saving. Keep the primary and any new
clarification available across retries.

For a tentative negative on support or lasting value,
check the proposition again against the supplied exchange without showing
the first vote or the suggested people. Only matching negative assessments
can retire a question, and the second must identify a relevant primary span
and rule out an identity gap. Retain the question if evidence is partial,
either result is unavailable or the assessments disagree. A missing contact
is a separate outcome. Clear stale suggestions for that identity and keep
manual search available. Explicit answers follow the ordinary confirmation
path.

A competing_people decision must supply two different visible contacts, each
with a source, span index and short explanation of the connection. Validate
the references, distinctness and span bounds. These checks do not prove the
model's interpretation. An incomplete comparison leaves the question open
with an unclear reference. Only a validated pair can expand the shortlist
through this extraction response. Other ordinary deferrals are limited to
the offered candidates. None of these hints authorizes a resolution.

Migration 0147 retains a private example when the owner confirms a contact
in a question. The pre-answer question, source fingerprint and selected
contact are saved transactionally with the decision. There is no backfill
from model decisions. Row policies restrict reads and writes to the owner.
Removing the learning receipt or contact deletes the corresponding example.
For local evaluation, `knowledge_review.regression_examples` checks current
source visibility and returns a replay job and a separate expected reference.
Keep expected references outside inference. The confirmation identifies a
person for one question and does not establish a fact or a global alias.
Never export private examples, prompts or outputs to an evaluation service.

Migration 0147 also distinguishes evidence-only waits from identity questions.
For a literal, unambiguous linked token in both the question and original
non-forwarded message, recheck the account's live mapping before hiding the
question. Only a missing-context wait with no further deferrals qualifies.
Preserve the claim and normal wake/expiry rules. A subsequent review must
establish the link again. Never fill in a human answer from this path.

`DECISION_MODEL` selects one served model alias for intent routing, knowledge
review, scheduled intelligence and Proactive Brain. An unset or blank value
disables all typed requests, including when Muse Glimmer is configured.
Use only a trusted gateway. Set `DECISION_MODEL_URL` to the complete endpoint
including `/v1/systemone` and `DECISION_MODEL_API_KEY` to its bearer key.
When the URL is blank, Brain uses `LLM_BASE_URL/systemone` with the decision
key or, if that key is blank, `LLM_API_KEY`. An explicit URL never inherits
the primary key. `DECISION_MODEL_TIMEOUT` applies to every typed request and
defaults to four seconds. Knowledge review disables environment proxies and
redirects and limits state to 12,000 bytes. For a fact vote only the proposition,
primary spans and supporting text are supplied. No candidate profiles, prior
votes or answer labels are included. An unavailable or invalid response
provides no vote. Never substitute another model for this check.

With routing disabled ask for a second opinion only when the primary assessment reports a routine
claim with at least partial support, or insufficient context with uncertain
value. Skip pending contacts, new clarification signals and confirmed answers.
Agreement in the same category creates a reversible evidence-only wait. It
cannot identify a person, create a fact or delete a question. Keep candidate
signals intact unless a verified literal link narrows them. Otherwise the
normal review applies. Reassess the decision on the next relevant signal.

#### Decision routing and graph investigation

Routing defaults on for Muse Glimmer and requires intake review and a configured
typed model. Override with `KNOWLEDGE_DECISION_ROUTING=true` or `false`.
Existing explicit overrides take precedence. Check `identity_review` in the
progress response for effective settings and `review_routing` in worker logs
for actual use. On first activation per account, the graph worker flags
unanswered active action and optional claims for one bounded review. It skips
archived, restored, quiet, ignored, answered, already signalled and leased work.
Migration 0150 adds a separate activation marker so previously routed accounts
also get one pass on eligible questions with no recorded comparison. A legacy
target gap that becomes eligible during admission can receive that pass too.
The normal four-claim refill and admission rules still apply.
Routing runs on unanswered ambiguous or
missing identity claims without new clarification. It does not rescan
historical sources. A single repair reuses the investigation. The typed
endpoint now also receives a compact comparison of up to eight visible
profiles and bounded context. Use the same trusted private gateway for both
models. The ordinary review runs when the typed endpoint is unconfigured.

OpenChoice first scores factual support and lasting value separately.
Only a supported, durable vote scoring at least 0.80 on both may go directly
to extraction and reconciliation. All other outcomes require a blind Muse
assessment. A missing score or failed request leaves Muse responsible and
disables the extra probes. No negative vote alone can hide a question.
These thresholds govern routing effort. They do not measure observed accuracy.

When the independent primary reference check has no binding, OpenChoice
chooses a relationship, a distinguishing fact, or earlier conversation
evidence. Below 0.75 use the bounded combination. Retain the original
speaker direction. Do not follow a quoted, conflicting or forwarded
reference. Use only visible contact endpoints for the current owner.

* For a role, follow the speaker's directed edges. Ask about at most 16
  distinct relationship labels. A plain expression needs one visible match,
  a score of at least 0.95 and a separate affirmative first-person check at
  0.90 to make a shadow suggestion immediately. A full 100-edge window
  cannot establish uniqueness.
* Rank current claims for the candidate subjects by overlap with primary
  text before the four-per-subject limit. Keep the existing visibility,
  validity, independent evidence and premise checks.
* For a name, check up to 48 previous messages in the same conversation.
  At most two short, current, non-forwarded matching turns can inform
  comparison. They have no citation handles. Refresh earlier messages and
  graph claim versions before applying any effects.

The contact comparator asks an independent yes/no question per candidate.
A score of at least 0.95 must win in both list orders with every rival at
most 0.10. A singleton still needs review. Escalations give Muse the
evidence without the scores or first winner. A selection must cite a literal
primary phrase. A separate conflict check at 0.90 can veto it. A Muse
selection among multiple contacts must also survive a blind reversal. Missing
profiles, excessive alternatives and invalid output cannot select a person.
An empty relationship search falls back to bounded history and, for a
named message reference, the prior-turn window. An exchange search without
usable earlier turns also checks history. Directed links can involve the
verified sender, reply or thread author, direct peer, owner or an event
participant. A bystander in a nearby message is insufficient. A rival with
less known history remains a possible match.

Both comparisons receive the same owner label, directed roles and up to
three two-step paths per candidate. Use a reciprocal label only when the
graph supplies one. Intermediaries need a unique visible name and cannot be
competing candidates. A named, non-forwarded message with multiple choices
can also use a verified incoming sender or a direct recipient. Check up to
24 native, non-cancelled events from seven days before through one day
after the message, using the owner and start date index. Check current
readable EVENT_CONTACT links for at most 32 endpoints. Include at most two
events per candidate linking the peer and a different person with a known
role relative to the candidate. Do not send guest lists. A question about
attendance establishes no attendance. These extra links are comparison
context only and cannot be cited as evidence. Count paths and shared events
in identity_discovery without logging names or titles.

Migration 0150 keeps a temporary reference and comparison on the exact
wait, separate from the question. A suggested contact can subscribe that
wait to new contact evidence through the existing indexed contact list.
The ordinary relevance screen, extraction, reconciliation, citation and
revision checks still apply. The model never sees an earlier winner or
score. A suggestion cannot narrow the options, hide a question, write
an answer or authorize a fact. The next substantive review replaces
the trace. Screening out unrelated evidence preserves it.

Only a confirmed answer on that same question records agreement with the
suggestion and with the first OpenChoice ballot leader. A tied leader or
missing prediction stays ungraded. The answer's calibration column contains
only agreement flags, route, order stability when tested and score bands.
New first ballots include five percentage point lower bounds for the top
score and its lead over the runner-up. A single option has no margin.
Older answers without those fields cannot be retrospectively bucketed.
Keep calibration outside regression example inputs. These answers cover the
subset of questions presented and answered, so report sample size and
coverage before changing routing thresholds.

### Confirmations and later context

Migration 0151 gives prior, still-visible confirmations one recovery wake
when the owner, source fingerprint, statement, claim key and contact match
and the deferred receipt is active and unleased. Preserve pending signals.
New confirmations immediately leave both question lists. A confirmation
fixes one person's identity on one claim through extraction and reconciliation.
The first pass reports only fact_support and findings. The controller supplies
owner_answer for a positive finding and requires the primary citation and the
confirmed person. Both passes must still agree on the person and factual
support. Recheck the answer receipt, owner, live contact and revision under
lock before committing a finding. Unsupported claims can retire. A remaining
factual gap keeps the answer, watches the selected contact and can receive
new evidence without asking for identity again. An unrelated contact change
cannot restart the answered claim.

Keep review_count and the last cause, stage and outcome on the answer in
the same transaction as the worker receipt. Counts start with 0151.
Resolved requires a recorded knowledge effect. An absent wait alone does
not establish success. The synthetic review regression follows recovery
through a separate, actionable source and checks that only a supported
preference personalizes the proposal. This tests the production controller
and persistence with scripted model responses.

Migration 0152 retains the reference locator separately from the prediction.
After confirmation, reconsider other automatically admitted questions in the
same part about that name. Reuse an answer only when the owner, source
fingerprint, part, plain named expression and span match, the text has one
occurrence, the contact remains a live choice, and no competing answer exists.
For a single older answer without a locator, the existing independent locator
may recover the disputed words without seeing the choice. Never extend a
first-name convention to other occurrences. Retain the originating claim key
on the wait and revalidate the answer and candidate set before saving.
There is no second answer, prediction grade or implied confirmation of a fact.
Explicit archives and manually restored questions remain separate.

When a confirmed claim is incomplete, check up to four current, readable,
non-inferred claims for the selected contact and nearby native events linked
to that contact. Follow the links to the original source parts. Rank bounded
results by shared terms, skip stale, duplicate, generated and forwarded
material, and supply up to three additional passages. The additional review
must cite both the original and a relevant additional passage. Recheck the
graph links and revisions at commit. A negative search leaves the gap open.

When reconciliation keeps the primary person and adds exactly one related
person without removing another, independently review the original candidate
without showing the suggested addition. A confirmed original can stand alone.
Accept the addition only when both reviews independently include that person,
cite the same multi-part name on primary evidence and the owner directory
still identifies a single matching contact. Changed primary roles, dropped
people and unverified additions remain blocked.

On upgrade only live deferred answers at the incomplete model or changed
identity stages receive a recovery wake. Incomplete cases with no additional
evidence skip inference. Do not replay settled claims or historical work.
See [proactive outcomes](PROACTIVE_INTELLIGENCE.md) for what happens next.

The worker's learning counters distinguish graph links to candidates
(`identity_candidates`), other actors and additional history or turns
(`identity_discovery`), and the facts and edges that fit each extraction
request (`identity_context`). Repeated attempts can produce more than one
request per review. `identity_ballot`, `identity_reorder` and
`proposition_gate` record thresholds and routes without names or text.

#### Which questions reach the app

Migration 0148 separates a retained claim from permission to show it. Active
unanswered waits start pending. Archive and restore remain explicit controls.
The knowledge worker checks one claim between learning batches, after at most
three learning turns or when idle. Each attempt reserves its own deadline and
releases the connection before inference. A changed receipt, wake, answer,
expired question or superseded reservation invalidates the result. Provider
deferrals delay evaluation without spending the three error attempts.

For a focused review the controller rechecks the located plain name in its
original source span and reads the owner's current matching contacts. Quoted,
conflicting, unclear or partial-token references stay quiet. For older
receipts, use the name shared by the question and source. If that is
inconclusive, require exactly one competing set among saved contacts whose
name appears in the source and proposed statement. Migration 0150 retries
visibility checks only for active quiet target gaps with at least two
watched contacts and no answer, queued review or evidence-only flag.
The app's question names the admitted expression. Forwarded or
unattributed messages and imported records stay in background investigation.
Verified links return to identity review. An unresolved contact proposal can
block asking. Only eligible choices reach the model. A positive first assessment
gets a second, more conservative check with the same evidence and no first vote.
Both must find factual support, future usefulness, an unresolved person and a
question the owner can answer by selecting a contact. Only two action votes
give the question priority. This changes ordering and visibility only.

Counts, pagination and answer checks share one visibility filter. Show one
question at a time for the same source part, name and matching contact set.
Every answer applies only to its own claim. An unrelated contact signal keeps
the previous assessment. Relevant new evidence reopens review and up to four
current supporting references inform the next visibility decision. A quiet
wait can receive a new review window on a contact signal even after its original
deadline. Accepting a task revisits its exact cited parts and can nominate
related waits through the assignee. Only the existence of a still-visible
pending task informs admission. An assignment never proves who the source
meant. Explicitly archived questions stay archived.

#### Measuring identity separately

The PostgreSQL benchmark in `tests/test_knowledge_waits.py` runs the worker,
source loaders, controller and proposal flow with synthetic model responses.
A later turn supplies the missing connection, either through a saved candidate
or a comparison-only subscription. The positive branch requires both
citations and makes the preference available to later work. Omitting the
clarifying citation keeps the preference out of the new proposal. In both
branches the task needs independent current evidence. This checks propagation
and access boundaries, without estimating a model's success rate.

For a local snapshot, call `scripts.identity_controls.provider_controls(cur,
owner, cutoff, limit=200)` inside an owner-bound read-only graph transaction.
It checks recent non-forwarded Slack messages outside the wait queue against
their account's visible actor links. The controller receives the exact span.
Each positive has four counterfactual checks covering forwarding, quotation,
loss of visibility and link removal. Report the distinct contact count and
coverage alongside accuracy. These are provider-link checks. They do not
test span location, the accuracy of the underlying contact mapping, or
whether the claim should become knowledge.

The offline `question_band` scorer keeps the decision to interrupt separate.
Only consider optional review when both assessments find an established,
useful claim and an answerable identity question. Check for one disputed
name in both the question and the source, at least two matching suggestions,
and no pending proposal, forwarding or verified resolution. Disagreement
and missing context stay available for investigation. The scorer cannot
delete a wait, apply a contact or change app visibility. Evaluate whether
an active commitment depends on an answer separately from enduring value.

An event participant's exact single-name alias can supply a scoped naming
option. Conflicting participants block it. For imported records, review can
consult up to four current, learnable user turns from the original owner's
thread. Attribution to self requires a citation to a turn in that thread in
addition to the original record. The import's default subject proves nothing.

From the orchestrator directory, `python -m scripts.identity_benchmark` runs
only fictional cases using the configured model. Keep the 20 development
cases and 10 holdout cases separate. The runner uses the worker's two
structured requests and controller, without database access, graph retrieval,
reconciliation or persistence. It includes English and Portuguese contrast
pairs, known links, ambiguous names, quoted and forwarded speech. Expected
references, support and value labels are available only to the scorer.
Use `python -m scripts.identity_benchmark --openchoice` to score the same
synthetic evidence against the typed support and value questions only.
Use `python -m scripts.identity_benchmark --routed` for the combined decision.
`python -m scripts.identity_choice_benchmark` tests 60 contact comparisons
with known answers or deliberate ambiguity. `python -m scripts.identity_graph_benchmark`
tests the same 12 role expressions with and without a synthetic speaker
graph. Run the latter with graph database settings unset. It supplies the
located expression and tests the routing and graph walk, excluding locator
accuracy, SQL retrieval, fact validation and persistence.

Report correct references over known positives, false links over negatives,
correct abstentions, invalid responses, support and value agreement. A wrong
person and a missed match are separate errors. Keep open questions without
labels as coverage only. Historical automatic findings test agreement with
the previous system. Their subject might differ from the disputed person.
Count only an independent answer as an accuracy label. Keep these measures
separate from validated findings, retired questions and actual writes.

A non-forwarded outgoing direct message can supply a `direct_peer` from its
account's conversation or selected Slack peer and current readable identity
link. The recipient is context only. A peer link never establishes the speaker
or the subject of a third-party statement. Prioritize candidate relationships
and show edges only when both endpoint profiles fit in the review context.
A graph role alone cannot establish who a statement concerns. Keep these
suggestions live on the review screen. Recheck candidate links before writing
a resolution and keep the question open if the supporting context changed.

The extraction stage owns the initial wait decision. For an exact reference
the controller derives the decision from the separate factual assessment.
An incomplete primary with a linked token requires a supported lasting
attribute, meaningful experience, decision or commitment. A routine-only
assessment without a finding gets an independent exchange check. Require
another routine-only result pointing at the same primary span and no
remaining identity gap before retiring it.

Reconciliation checks the proposed
knowledge and keeps supporting citations for existing facts. An empty result,
renewed ambiguity, a controller rejection and a protected write are distinct
outcomes. Reconciliation distinguishes supported, existing, ambiguous and
unsupported results. Require an existing ID for a duplicate and preserve
the proposed subject and related people across both passes. Allow a verified
sender identity and its linked contact to represent the same speaker.
An unexplained empty reconciliation gets one more check against the same
evidence. Explicit disagreement leaves the question open without a retry.
A renewed deferral keeps the question open. Migration 0144 retries paused
missing_wait_decision failures once when the unanswered question is still
active, signalled and outside a live lease.

### What a saved question can establish

For an open identity question extraction retrieves a bounded set of
current facts by candidate and linked speaker from the graph. The lookup
checks the account, read grants and current premises. It considers at most
four recent facts per subject and 80 total. The prompt includes up to two
short statements per visible candidate and 12 overall, with one per candidate
before a second. Exclude inferred, deleted, expired and unsupported history
and any fact citing the supplied source set. These hints carry no citation
handles. Reconciliation retains the normal existing-fact search. A changed
or revoked background version invalidates the proposed write.

The initial extraction uses medium effort for multiple candidate references.
The response schema omits unavailable grounds such as an owner answer when
none was supplied. For pending contacts, return the visible contact proposal
statuses citing this exact source revision. An empty list means no visible
proposal, and a proposal may concern another person on the same source.
Neither establishes a person's identity. When the check finds no pending
proposal, the review schema excludes `pending_contact` from renewed deferrals.
Only other supplied source parts can be listed as supporting references.
The identity_context log includes
counts, proposal availability and requested effort without personal content.

When both passes identify the same person through a literal multi-part
name, an omitted option number can be recovered only for a unique source_name
option. Require its exact spelling in each primary citation, check against
the owner's contact cohort again and reject conflicting selections. This
rule never supplies a missing alias, participant choice or family role.

For saved questions about original Slack messages, match literal user mentions
using the message account, workspace and exact provider user ID. Supply only
the owner's identity or a readable linked contact. A direct_mention decision
requires the same mentioned subjects in the primary citations of both passes.
Recheck the current links at commit. A mention by itself cannot establish a
role, authorship, assignment or a lasting fact. Forwarded messages, unlinked
users and matches confined to another workspace supply no such link.

The original source is mandatory. The previous classification and tentative
statement describe what was missing at the time. Reconsider them against
current evidence. For messages, compare timestamp instants across UTC offsets
while requiring unchanged text, authorship, forwarding and attachment state.
For a renewed deferral of the same assertion, keep up to five distinct supporting
parts, retaining earlier evidence first. New support must have been supplied to
the review and remain current at commit. Ask for a single fact with a structured identity_basis.
A request to review a fact never authorizes creating a contact or carrying
out a task. A first-person self-report may use the original speaker reference.
Forwarded messages have no such reference. A quotation or a person mentioned
by that speaker requires independent identification.

The source loader follows direct reply and thread parent edges in the same
account and conversation, even beyond the nearest messages. Only current
readable revisions may reach the model. Deduplicate supporting source parts,
retain explicit link references and recheck the links before committing.
A clarification needs a supporting citation as well as the original one.
A named person needs an unambiguous spelling in a retained citation and
a fresh check against the owner's address book. A unique owner profile
anchors relationship edges when the evidence uses family roles. A relationship
alone cannot establish that a specific person was involved.

The identity_review log reports source kind, question category, model basis,
validation stage and availability of speaker, parent and graph context.
Use claim_review and the post-commit wait_decision to distinguish proposals
from saved results. A missing contact, competing candidates, indirect speech,
unclear referent, conflict or missing context can all justify waiting.
Aggregate diagnostics exclude question text, names and identifiers.

### Profile reads

Migration 0144 validates all overview pins as one set of graph inputs.
A nonempty overview needs pins. Every pin must still identify the current
readable version with valid premises. The self feed matches the account
principal in primary and related participants and skips ranking work for
an empty search. The owner-scoped graph_profile_search table keeps words
and vectors for current primary self claims. The existing claim and embedding
writers refresh it and erasure clears its terms. Personalization ranks
up to 24 candidates, excludes standing instructions and checks live access,
version and premises before returning any text. Slow or failed personal_lookup
calls report embedding, connection, owner binding, query and fetch durations,
row count, vector dimensions and SQLSTATE without identifiers or content.

The naming preference lookup filters current self preferences using a partial
index on graph assertion versions. It excludes active instructions and inferred,
expired and deleted claims. Read each matching statement through the authorized
knowledge view, including its current graph premises, before use.

### Summary graph checks

Validate the union of the input manifests in canonical node order before the
publication update. Check each exact visible assertion version when inserting
the pins together in the publication transaction. A changed basis schedules a
fresh read after ten seconds. Logs record the failure stage, exception class
and SQLSTATE without evidence. The invalidation_cause counters separate graph
changes delivered, actual dirty summaries and those dirtied after a delivery
lag over 60 seconds. A late delivery can still be necessary. Synchronous claim
writes also invalidate subjects and are outside the delivery counts.

For a batch of up to ten graph changes, group dependency traversal by root
and update a matching published revision at most once. Retain the writer
snapshot check for every individual change. Attribute the change to the
earliest applicable delivery. Acknowledge only live leases in the same
transaction. Roll back on lease loss, with individual retries on a batch
error. Count deliveries separately from affected summaries.

A worker can reuse a first-pass generation for up to 15 minutes, with a
256-entry process-local limit. Require the same owner, subject, last published
version, ordered model inputs, claim versions and presentation rules. Reuse
does not extend the deadline. Always reload visible inputs, clean the text,
revalidate current manifests, check the lease and revision and repin in the
publication transaction. The completion log records reused separately from
repeat_15m. A restart, changed input, fallback or missed publication can
require fresh inference.

For a single event, including imported meetings and accepted proposed events,
review current visible EVENT_CONTACT links separately from owner naming defaults.
An external ID or calendar metadata does not invalidate saved contact links.
The summary of an imported event still does not establish owner speech.
A unique same-name participant can disambiguate a cited action in that event
when both model stages agree. A person merely discussed in the record need
not be a participant. Recheck the link after inference. Unaccepted proposal
suggestions and calendar attendee lists do not qualify as event links.

Migration 0155 returns open, unanswered event questions with a participant
link to admission once. Subsequent participant additions and removals also
invalidate admission for that event, even when its text has not changed.
Preserve explicit answers, archives and restores. A unique matching link
triggers background review without prompting the owner. It never writes an
answer or a fact by itself.
