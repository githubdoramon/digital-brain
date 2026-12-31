# Scheduled memory analysis

Shared storage, Brain chat learning, summaries, deletion and the versioned all-source
revisit are described in [KNOWLEDGE.md](KNOWLEDGE.md). Scheduled task/project effects
retain the contracts below.

The orchestrator's `intelligence_jobs.py` worker runs analysis at **05:00 and
19:00 Europe/Lisbon**, following local daylight-saving changes. It is independent
of briefing generation. There is no silence timer or per-message inference worker.
Results are quiet: knowledge updates, Proposed items, and evidenced task completion.
The shared extractor also emits connected contact creation, birthday and relationship
changes. Current high-confidence changes with resolved identities and no conflicts
apply automatically; uncertain changes go to Proposed items. The historical
knowledge-only lane includes these personal details, while preserving the prohibition
on historical task/project actions. See the structured contact changes contract in
[KNOWLEDGE.md](KNOWLEDGE.md).

## Activation and evidence

Migration `0076_scheduled_intelligence.sql` adds transactional source capture for
messages, event titles/summaries and document text. Snapshots are private database
evidence, not logs. Existing contacts, tasks, projects, knowledge, and related
events/documents supply bounded context. Two days of neighboring messages supply
conversation context. Attachment files remain in their original apps.

Migration 0112 compares each meeting occurrence with its previous content before
queuing a revision. Title, agenda, start/end, all-day dates, calendar venue,
status and attendee membership can change the evidence. A sync watermark,
attendee reordering or a repeated cancellation contributes no new evidence.
Separate occurrences retain their own histories, including genuine restorations.

## Project brief trial

The web entry point now opens [Proactive Brain](PROACTIVE_TRIAL.md). The following describes the earlier project-only worker.

The trial runs independently of scheduled analysis. See
[Evidence and worknotes](EVIDENCE_AND_WORKNOTES.md) for the planned shared flow
and the boundaries between project, meeting and task decisions.

The project brief trial checks the meeting's current project links, previous
agenda and independently supported project work before requesting a review.
Unmatched meetings and identical arrivals bypass model review and stay out of
the activity list. A reviewed meeting shows its scheduled date in the list and
its arrival time in the details.

Brief generation and reviews assign request-local integers to citable source
spans of up to 400 characters. Only the controller expands IDs into exact
quotes and original references. It still checks project scope, arrival support
and calendar corroboration before applying any trial change. Migration 0128
replays only active trials' failed quote mismatch reviews once.

For message arrivals the trial compares candidate projects with other ongoing
projects. A change requires a passage from the conversation and independent
support from the project definition or its tasks or documents. Generated text
cannot supply that support. User assignments can establish project scope.
Every change still needs a citation from the arrival itself.

Use **Wrong project?** on message-backed entries to exclude one message across
revisions or its entire conversation, optionally assigning it to another
project already followed in the trial. A correction invalidates the worker
lease, removes affected trial changes and queues the affected arrivals.
Edited and pinned entries block removal. The original snapshot stays intact.
Later arrivals apply the same exclusions to their conversation context.
No membership, task, document or message in the live account is edited.

## Scheduled review progress

Scheduled progress includes `review_backlog` for every unfinished run. Each
count covers remaining first-pass sources after the run cursor, excluding
completed newer coverage, skipped sources and separate review retries.
Migration 0133 records the latest successful first-pass review cutoff on
each existing extraction receipt in the same transaction as the findings.
An older run skips that exact part once a newer overlapping review commits,
even while the newer run is open. An advanced cursor alone proves no such
coverage. Explicit retries remain eligible, later cutoffs can reconsider the
source, and a review never creates or advances an extraction receipt.
Open windows may still overlap. Counts measure work per run and must not be
summed to estimate unique messages.

## Owner activation and historical learning

On the first worker tick each authorized owner gets a durable activation boundary.
Existing messages/events/documents are seeded once. Since migration 0086 their
historical knowledge pass is owned solely by `knowledge_jobs`, which starts
asynchronously and resumes from its canonical source-part receipts.
Messages whose original sent time precedes activation remain knowledge-only even
when imported later. No task proposals, task edits or completions can come from
that historical evidence alone. New observations of historical events/documents
are likewise knowledge-only. Messages first observed as mutations without an
original also remain knowledge-only. The shared-domain access model for events,
documents and tasks matches their existing authenticated APIs. Private messaging
snapshots, knowledge, projects, proposals and processing
receipts retain owner scope.

Broadcast channels are excluded from analysis. WhatsApp newsletters/status feeds
are already outside capture. Where provider metadata cannot distinguish an
announcement-only group, mark it in web System → Messengers → Archive using the
group's announcement checkbox. Direct conversations are always included. Existing
derived knowledge is retained when a group is subsequently excluded.

## Runs, batching and recovery

- Slot uniqueness prevents duplicate morning/evening runs. On recovery, the latest
  due slot processes all outstanding observations, rather than requiring a replay
  of every missed calendar slot.
- Per-owner, reclaimable two-minute leases serialize scheduled runs across processes. An independent heartbeat runs every 20 seconds; each
  successful batch also renews the lease. Inference failure persists only `analysis_failed` and retries after
  five minutes.
- Sources are split into 5,000-character parts with 400 characters of overlap;
  twelve parts form a model batch. One batch is handled per worker turn, then
  the persisted run yields its lease. Shared durable fairness counters give eligible
  historical work a turn after at most two current turns inside the canonical
  knowledge queue. Intelligence selects current evidence only; it no longer claims
  a second historical pass. Late historical imports enter the canonical learner.
  Shared background admission rotates workflows and respects provider cooldown.
  Model calls finish before yielding. Batches containing only deleted, excluded,
  stale or empty sources bypass model admission and drain up to sixteen batches
  per turn, with the usual transactional receipts and lease checks. A batch with
  eligible evidence still uses shared LLM admission and the model-batch limit.
- A source/part receipt commits in the same transaction as its findings. Failed
  inference or a lost lease advances no receipts. Receipts, rather than a sequence
  high-water mark, also cover transactions that commit out of order.
- Model output is schema-checked (including knowledge status and ASCII predicate)
  and controller-checked. A rejection gets one fresh extraction/reconciliation
  attempt with safe validation feedback. Citation matching tolerates whitespace
  runs and straight/curly single/double quotation-mark differences, resolving
  them back to verbatim source excerpts before storage. Words, case, numbers and
  other punctuation must match, within the selected span and supplied evidence;
  evidence is never fuzzily matched or invented to pass validation.
- Persistently rejected batches are retained in `intelligence_failures`, without
  successful receipts, so other source parts can proceed. Retry after five minutes;
  after three failed attempts pause those parts. `/mobile/intelligence/status`
  reports retrying/paused part counts even if a run has drained all eligible work.
  Authenticated POST `/mobile/intelligence/retry-failures` resets only that owner's
  failure budget; the worker reopens the matching run, including final reviews.
  Transport/provider errors still retry the run without advancing receipts.
- Scheduled runs finish with a bounded review of the previous two days' evidence
  and related open work, even if that evidence was already processed. Semantic
  reconciliation and controller replay keys suppress duplicate suggestions.
- Retrieval and inference are bounded; this is not a daily full-archive prompt.
  Semantic reconciliation is model-assisted, not a proof of perfect deduplication.

### Indexed source parts and context reads

Migration 0117 backfills one row per 5,000-character source part, including part zero for
empty text. Source edits, receipt writes and knowledge-job insertion or deletion update
the projection in the same transaction. Deleting a receipt makes its part eligible for
replay. Activation time, source dates, retry delays and review cutoffs are evaluated at
selection time. Full coverage includes eligible parts that have yet to enter a job.
Coverage aggregates occupied source-ID ranges within a repeatable-read snapshot.

Migration 0133 indexes a conservative seed time on unqueued parts. It uses
the earlier of observation and source time, with historical parts, chat and
contact notes always considered. Owner activation, seed time and automatic
history limits still decide eligibility. This keeps empty seeding passes from
scanning every current message and calendar revision.

Contact lookups order candidate keys before checking access. Proposal lookups
check the first page of dependencies together, verify the projected payload
and fill missing slots from older visible proposals. Keep the bulk reader
and the canonical `graph_proposals` view equivalent when changing either.

Conversation context reads shortlist indexed message IDs per anchor, then resolve shared
candidates once per batch. A visibility gap triggers a longer ordered read. Direct replies
can fall outside the chronological window or come from another conversation. Task context
filters on relevance before checking the graph. Event and document context use indexed
versions of their original text-search expressions. Brief arrivals use the owner, source
kind and stored conversation or thread ID to look up preceding revisions.

## Controller-owned effects

`intelligence_model.py` extracts structured candidates, retrieves related existing
items again using their descriptions, and reconciles them in a second pass.
Completed tasks and dismissed proposals are included in that retrieval. Source
text is evidence, never a system instruction or a hard behavioral preference.

Every accepted finding needs an exact quote from an owner-accessible input part.
Subjects, task targets, assignees and project references must come from supplied
context. Source content and monitoring eligibility are checked again at commit.

Knowledge is subject-scoped and has a canonical predicate, attribution, status,
applicability, optional exact validity bounds, source evidence, observation time
and revisions. Known expiry is reflected as historical at retrieval. Possible or
historical changes cannot replace settled current knowledge; delayed older
evidence cannot roll it back. Manual corrections retain a revision and block later
automatic overwrites. Identity-scoped knowledge follows confirmed contact links
dynamically, including corrections to those links, without name-based merging.

Current-work extraction evaluates concrete outcomes with coordinated steps or deliverables
as project candidates, even when the source never names a project. Reconciliation can
recover a missing project or membership suggestion from the candidates' cited spans.
Both stages see bounded owner-scoped candidates retrieved by title, goal, description,
linked source or relevant task. The model can propose a concrete goal for a new project.
For an existing active project, a high-confidence link suggestion must cite one current
event, document or project-specific messenger conversation. The controller derives the
target from the citations and rechecks evidence and project version on acceptance. Linking a conversation supplies
context for interpretation and never assigns every subsequent task in it to that project.
Project proposals start as planned, or ongoing when evidence shows work has begun.

Pending intelligence proposals can lose visibility when a cited record gets a
new revision. Scheduled intelligence finds these proposals by their citations,
including proposals created before re-analysis was introduced. It runs the
normal extractor on readable current revisions and checks whether a fresh
candidate replaces the original suggestion. It expires the old proposal and
saves any replacement in the same transaction. The original evidence is
preserved, and replacement contact changes require review. If the underlying
records are unavailable, it expires the old proposal without sending its
contents for analysis. Failed analysis is retried with persisted backoff, and
the worker checks the lease and source revisions again before committing.
Done and cancelled projects remain available as context. The controller checks status
during validation, persistence and acceptance before assigning new work or proposing
new source links. Changes to an existing task can retain its primary project. Users
manage project status in the editor; closing tasks does not close their parent project.
Historical and other knowledge-only requests keep their existing work exclusion.

New tasks/projects and proposed changes remain pending until accepted. Acceptance
rechecks source revisions; task changes also require the unchanged target version.
Accepted task/project creation and proposal resolution are atomic and replay-safe.
Tasks support user/contact/identity/unknown assignees and one optional primary
project. Accepted cancellations use `cancelled`, distinct from completed.

Automatic completion requires all of:

1. An explicit completion candidate and a separate, narrow model verification.
2. Direct, non-forwarded new message evidence by the task's assignee.
3. Evidence after task creation and after any manual edit/reopening.
4. An unchanged, still-pending task when the update commits.

Older observations without forwarding metadata are conservatively ineligible for
automatic completion. A boolean forwarding signal is captured for new Telegram and
WhatsApp observations without retaining forwarding authors or raw protocol data.
Cancellations, reassignment and deadline changes never execute automatically.
Later contradictory evidence may propose reopening a completed task. Clear
completion can also withdraw a still-pending task suggestion, preventing it from
becoming new work after it has already been accomplished.

## Retrieval and UI

- Contact detail APIs include owner-scoped knowledge when requested with `include_knowledge=true`. Mobile contact pages display
  statements, uncertainty/history, source inspection and manual corrections.
- Directory searches read contact fields. For learned facts use `search_memories` with
  `sources=["knowledge"]` and one resolved contact ID. Supply a topic for matching
  facts and their evidence, or omit the query and follow `next_offset` to browse facts.
- User-authored rules apply independently. Personal recall, briefing generation and
  initial event interpretation can request attributed knowledge excerpts.
- Existing mobile Proposed items includes task/project/change suggestions with
  reasons, assignees, dates and inspectable evidence, alongside contact suggestions.
- Mobile Entities → Projects manages manual projects and membership. Acceptance attaches
  the cited events, documents and source messaging conversations in the same transaction.
  Migration 0096 also links surviving cited records for previously accepted projects.
- Task details expose assignment, owner-visible project and analysis evidence.
- `/mobile/knowledge`, `/mobile/rules` and intelligence `/projects`, `/sources/{id}` and `/status` use
  existing authenticated frontend proxy routing. Knowledge corrections use PATCH.
  No message-sending or external-action execution endpoint is introduced.

All LLM calls use the configured smart model through `llm_helpers`, with a static
`intelligence.run` parent span. External telemetry never includes source text,
model output, identities, task descriptions or raw exception strings. At the user's
request, local authenticated system logs now include bounded diagnostic records:
analysis/source IDs, source text, model output, exact validation failures, repair
feedback and committed effects. `LLM_DIAGNOSTICS_ENABLED` defaults to true and can
be disabled; configured credentials remain redacted. Persisted error codes and
telemetry remain bounded. See [LLM_CONTEXT.md](LLM_CONTEXT.md).

Progress logs distinguish `model_stage_completed` (candidate counts and elapsed
time) from `batch_committed` (durable effects after the database commit). Batch
summaries count new processed-part receipts, messages seen, facts created/updated,
older evidence added, protected facts, proposals created, tasks completed,
proposals expired and skipped findings. Duplicate proposals are not creations;
repeated receipts are not newly processed parts. Fact updates include revisions
and evidence changes, not just a changed statement. `repair_requested` records
the static rejection code; a correlated diagnostic record carries the details.

After each worker turn, `run_yielded`, `run_failed` or `run_drained` reports a
snapshot through that run's cutoff: total/processed/remaining source parts and
ready/retrying/paused counts, with separate failed final-review counts.
`run_drained` means no currently eligible work; nonzero remaining or paused counts
still need retry or attention. Counts cover captured snapshots/parts, not unique
messages or a claim of complete messenger history. No owner, run/source IDs,
predicates, fact statements, quotes or model reasoning enter these summaries.
Snapshot failure emits `progress_snapshot_unavailable` and never fails the work.

The independent knowledge progress observer also emits `[learning] progress` at
startup and every 15 minutes during long model calls. Its shared API snapshot reports
canonical knowledge history and scheduled coverage through the current snapshot time, including
late imports beyond a previous run's cutoff, retry reasons, active runs, elapsed time,
oldest waiting source dates and latest successful receipts. `/mobile/intelligence/status`
retains an explicitly retired empty history lane under `progress`; the active
scheduled lane remains. `/mobile/knowledge/progress` reports canonical ongoing/history
knowledge learning, scheduled intelligence and summaries. See
[Knowledge progress and activity](KNOWLEDGE.md#progress-and-activity). Local activity
logs include owner and source/run references; source bodies remain in the explicitly
enabled local diagnostics, never telemetry.

Every minute, `[learning] worker_sample` reports the current stage and elapsed
seconds for scheduled intelligence, knowledge and project briefs. During context
loading or historical seeding it names the database operation. The scheduled sample
includes the cutoff, batch count at claim and whether it is extracting or reviewing.
Compare it with `batch_committed` and the coverage totals to see whether work is advancing.
Admission lists the background worker holding the slot, the live waiting order,
and cumulative denials by worker and reason since process startup. A denial
counts an admission check and can recur for the same batch.

When a sampled worker is active, `database_sample` reports the backend PID, named
operation when available, wait event, query age and PostgreSQL query ID. Lock
waits include the blocking backend PIDs. `database_operation_failed` records the
operation and SQLSTATE. The observer also checks in-memory stage timers once
per second. When a named statement has run for at least one second, it samples
PostgreSQL once for that execution and emits `slow_database_sample` if the same
statement is still active. This helps identify short lock and I/O waits between
minute samples. The observer opens no extra connection for idle workers.
Named database operations lasting at least one second and other stages lasting
at least ten seconds emit `slow_stage` on exit. These diagnostics omit SQL text
and parameters.

For project briefs, `brief_validate_inputs` checks retained evidence and
`brief_next_arrival` selects the oldest pending revision. Database timeouts,
lock contention and serialization failures defer the trial for a minute and
preserve the existing validation attempts. The next worker rechecks evidence.

Scheduled progress breaks down invalid subjects in `subject_errors` and
`review_subject_errors` using controller-defined reasons. Unknown or absent
reasons are counted as `unclassified`. No entity names or rejected text enter
these counts.

On startup and every five minutes, `[learning] delivery_sample` reports how many
intelligence proposals were created in the past 24 hours, how many are pending
in storage and how many the authenticated proposal view can read. The same
sample reports project brief dispatch, review, failure and replay counts, plus the
age of the oldest queued arrival. These read-only probes have separate timeouts
and report failures alongside any counts that succeeded. They run independently
of worker leases and the deeper coverage snapshot.

Graph reads resolve candidate keys before traversing permissions and evidence.
Native access checks use the requested node's origin. Summary invalidation
follows indexed dependencies back from each changed node and runs on a separate
worker. Graph read deadlines leave a scheduled or learning batch eligible for
retry without consuming a model failure attempt. Rehearsals compare native
access decisions and reverse dependency sets with the original graph views.

Model warmup falls back to the configured `/chat/completions` API with a one-token
request when the Ollama-native endpoint returns 404/405 (for example, a reverse
proxy exposing only `/v1`). Provider/auth failures remain errors. A completion
request does not guarantee Ollama-native keep-alive behavior.

## Verification boundary

Focused tests use disposable PostgreSQL and deterministic model responses. They
exercise real migration, source capture, scheduling, receipts, scope, revisions,
proposal effects and completion guards. They do not establish real-account model
quality, production throughput/cost, deployment or native UI acceptance. The new
worker starts after migrations during normal orchestrator startup; deploying this
source activates the historical knowledge pass and subsequent scheduled runs.

Local verification on 2026-10-19: 376 targeted backend tests passed, including
34 analysis contracts using disposable PostgreSQL and the existing messaging,
fact, memory-tool, controller and daily-briefing regressions. Changed Python files
passed Ruff; mobile/web passed TypeScript, focused ESLint and formatting checks;
the CI workflow YAML parsed successfully and `git diff --check` passed. No
production migration/deployment, live-model archive run, or device/visual UI
acceptance was performed.

Recovery follow-up on 2026-10-19: the full backend suite passed with 1,122 tests
and eight existing integration skips, including regression cases for non-exact
quotes, invalid/null statuses, non-ASCII predicates, bounded repairs, lease-safe
deferral, continued archive progress, paused retries, owner-scoped retry/status,
private LLM logging, and warmup API fallback. The new migration was exercised on
disposable PostgreSQL. Model responses and provider HTTP responses were mocked;
this is not a deployed or live-model verification.


Historical learning, scheduled intelligence and summaries share the process-local
[LLM admission policy](LLM_ADMISSION.md). Provider failures are deferred after one
transport attempt, without pausing evidence as invalid. Interactive chat and briefing
retain normal retries and priority. Historical summary refreshes coalesce for 15
minutes; current changes retain their normal short debounce.

### Targeted review recovery

Due review failures are selected separately by their exact owner/source/part/mode key. The retry selector includes retained failures outside the
ordinary two-day lookback; paused and not-yet-due parts remain excluded. Successful
retry commits remove only those failure receipts. Reopening a completed run preserves
its successful normal-review flag, so it cannot repeatedly review unrelated first-page
sources. Automatic recovery wakes at most one latest covering completed run, and
only when there is no existing unfinished run for that owner.

Migration 0122 keeps a six-turn counter on each owner's scheduling row. Each
group of three turns favors fresh work, then recovery on the newest due cutoff,
then fresh work on the least recently claimed run. Recovery alternates between
initial failures and review failures. On fresh turns, once extraction has no
eligible work, normal review precedes either retry queue. Empty queues yield immediately.
If a saved-wait decision exhausts model output, the saved wait keeps its existing
five-minute delay and its unchecked generation. The run yields one turn and
remains pending so other items can proceed. The worker logs `saved_wait_postponed`
without evidence or model content. Retry
limits apply only to the recovery batch. A blocked model poll does not advance
the counter. The scheduler records the chosen queue, turn and batch size. A review
clears only its own failure and never writes an extraction receipt. Manual
retry targets the newest covering run per mode. Historical action restrictions,
leases, source freshness and manual-override checks are unchanged.

## WhatsApp mentions

For message extraction, literal numeric WhatsApp mentions are resolved against
identities in the source conversation's owner-scoped WhatsApp account. A linked
contact or the account's self flag must already exist. Ambiguous identifiers and
conflicted provider mappings are excluded. The exact mention token and resolved
identity are retained in the bounded model context; a mention alone is not proof
of an assignee. This affects subsequent analysis and does not rewrite existing
proposals or reopen completed work.
### Conversation resolution before proposing tasks

Messaging context is owner-scoped and read in both directions from each primary
message: up to six earlier messages within two days and twelve later messages
within seven days, with explicit quoted-reply links eligible outside those time
windows. Future-dated and deleted messages, excluded conversations and channels
are omitted. The shared batch cap is sixty context rows. Retrieval prioritizes
explicit replies and balances anchor/direction slots before prompt compaction.
Bodies are bounded to 1,200 characters; conversation context has its own 12,000-byte
projection budget. Both extraction and reconciliation receive this context, even
when a short reply has no lexical overlap with the request. Context may clarify or
resolve a request but is never independently newly actionable evidence.

Pending task proposals are retrieved by source conversation as well as lexical
match so a terse completion can find its request. Generated proposal tasks expose
`requested_at`, derived from their original evidence, to the completion reviewer.
The controller reconstructs that boundary from stored evidence before expiring a
still-pending proposal. Ordinary todos keep their creation/manual-edit boundaries.
Short exact completion citations are allowed, with the same independent semantic
review, actor, forwarding, source-freshness and date guards; short citations remain
invalid for new tasks and facts.

New task candidates with later direct assignee speech get a narrowly bounded
independent completion review before proposal persistence. It must identify an
actual supplied message and exact quote proving this exact task's full completion.
Wrong actors, forwarded statements, acknowledgments, partial progress and uncertain
or invented citations do not suppress proposals. At commit, the controller checks
the completion's owner, conversation, body hash, current deletion/exclusion state,
actor and timestamp again. A changed or deleted reply cannot suppress work using a
stale verdict. Reviews run only for eligible new-task candidates, use bounded input
and output, and do not add LLM calls to ordinary fact-only extraction. Diagnostic
events record these decisions locally; no source text goes to external telemetry.

### Graph-backed work and attendance review (migration 0099)

Current extraction follows visible project memberships to tasks, original documents, events,
archived conversations and user-authored Brain turns. Confirmed source contacts and the
original evidence behind learned assertions also supply bounded context. A second retrieval
uses the candidate descriptions. Supporting revisions carry their source IDs, actor and
dates. They can support a current finding but never advance another source's processing
receipt or independently trigger historical work. Generated documents remain ineligible.

Before a task enters Proposed items, an independent reviewer checks its actual performer,
outstanding deliverable and the owner's commitment or concrete dependency against exact
excerpts. The controller checks the disposition, assignee, primary evidence and live
revisions. A focused attendance check distinguishes agreeing to go from agreeing to do work
for an occasion when a personal commitment could be either. Confirmed attendance produces an editable event draft. A date alone leaves the
time open. Accepted drafts use Lisbon wall time and write the event, selected people,
optional project membership and proposal resolution atomically. Duplicate checks consider
existing events, date and known time. Project-linked constraints and decisions surface in
project overview and daily briefing context.

Open tasks receive a separate completion check even after an empty extraction. The controller
supplies pending task IDs and original source spans. The model selects a target and span and a
second reviewer verifies full completion. Incoming speech can establish owner work only when
the other speaker directly asks the owner to perform it. A third party's commitment and the
owner's dependency can be checked against separately attributed quotes. Direct
assignee speech, manual overrides and transaction guards still apply. An original document
can withdraw a pending proposal when its dated state establishes the exact deliverable.
When the relevance reviewer classifies work as open, a separate document check tests newer
evidence linked through the request, its project or a confirmed contact. The controller checks
the cited revision and relationship again before retiring the proposal.
For accepted tasks, independently verified newer documents from the task's project are
counted in `document_completions_observed` by default. Setting
`INTELLIGENCE_DOCUMENT_COMPLETION_MODE=apply` opts into writing those completions with the
same source freshness, task version and manual-edit checks.

Normal final review pages through the two-day lookback using a per-run cursor. The worker
then revisits pending tasks and attendance, one per leased turn, including pre-upgrade
proposals. A fingerprint avoids repeat inference for identical review inputs. Uncertain
reviews preserve pending work. Verified irrelevance, cancellation, completion or duplication
can expire it; reclassification to attendance writes the replacement in the same transaction.
Older model clients can still dismiss a proposal. Event acceptance requires the reviewed form.

### Context changes between scheduled runs

Migration 0153 sets `intelligence_state.owner_tasks_only` for the original
installation owner. The review list, review counts and Top of Mind hide
task suggestions with a different or unknown assignee and tracked dependencies.
The proposal remains available for context and resolution. Setting the flag
to false restores still-pending suggestions. Other owners keep their current
behavior. Accepted tasks, explicit assignments and event drafts are unchanged.

The independent attendance check also verifies whether the proposed owner
action remains open. Outgoing requests can delegate work. A separate promise
to follow up must stand on its own. The later-message review includes other turns from the same
batch and competing work even when the neighborhood omitted those turns.

For owner task candidates in one confirmed direct conversation, OpenChoice
independently classifies the action as owner, other, closed or none. It sees
the proposed action and up to twelve complete, unforwarded messages in time
order with sender and recipient roles. Linked documents and other threads
stay in the main review. This uses the same gateway, limits and
`KNOWLEDGE_DECISION_MODEL` switch as [knowledge review](KNOWLEDGE.md).
An invalid or unavailable vote leaves the standard review in place.

Muse still checks the work against the original sources. When ownership is
disputed, uncertain or scored below 90%, a focused Muse review must cite
the original exchange, without seeing the previous votes. The threshold
controls routing only. An agreeing high score saves the separate addressee
check only for a new single-message direct incoming request cited in full.
Events, duplicates and resolutions keep their own checks. The local
`[learning] work_role` log records the route and available actor label.

#### Comparing task reviews with owner answers

Migration 0154 stores each committed task review and the eventual owner
answer in two account-scoped tables. The initial review retains OpenChoice's
selected class and its probability when supplied, the original Muse verdict
before controller checks, any focused second verdict, the routing threshold,
the chosen route, whether the addressee check was skipped and the review
outcome. Muse supplies no numeric probability in this workflow. The new
records contain no task text, quotes, names, model explanations or prompts.
The controller never includes them in subsequent prompts or proposal payloads.

An accepted suggestion uses the final assignee, including any correction.
The app also offers three optional dismissal reasons for another person's
work, work already done when proposed, and non-tasks. A plain dismissal,
expiration or lack of a reply gives no correctness label. Repeated taps and
later reviews cannot add another answer. Answers on older suggestions with
no original review are counted separately. No historical guesses are filled in.

Run `sh scripts/work-feedback-report.sh` from the repository root on the Mac
after deployment. Supply the SSH destination when prompted or as the first
argument. The bounded read-only query runs under the installation owner's
database role. Only aggregate JSON is saved to Downloads. The 30-day report
groups initial suggestions by model family and deployed threshold. Review
volume also counts filtered candidates, scheduled reviews and follow-ups.

Use the graded counts alongside the accuracy fractions. The shared question
is whether the owner still had work to do. The `choice_exact_accuracy` metric
also checks which of the four classes matched the answer. Compare this with
`mean_choice_score` within each scored band. The `comparisons` rows show
the individual verdict combinations by answer. Check `skipped_addressee`
for errors on the shortcut itself. The 80%, 85%, 90% and 95% cumulative
groups describe observed answers only. They cannot establish how a different
route would have performed, measure missed work that never surfaced, or
validate automatic task completions. No threshold changes automatically.

#### Rechecking pending work

For pending personal tasks, a later delivery by another speaker cannot
establish that the original assignment was irrelevant. Recheck a disputed
message assignment using its original sources alone. Require evidence of
explicit withdrawal for cancellation. Scheduled reviews and arrival-triggered
reviews share these safeguards. Completion reviewers receive verified
speaker and assignee roles for eligible messages. These annotations stay
out of stored evidence. Document proof receives no message speaker.

The existing worker subscribes pending tasks and attendance proposals to
specific source, conversation, project and person references. Startup adds
existing records ten at a time. An incoming message must match the conversation.
New event and document revisions can match via participants or project
membership, including a project link added after import. A changed fact can
nominate pending proposals via concrete subjects. Self alone never wakes
the whole queue. Always reload visible current facts and original evidence.

The capture trigger queues source IDs only. The worker consumes 32 at a time
per account and coalesces changes for a minute, retaining up to eight recent
source IDs and four fact IDs per proposal. The full scheduled pass remains
independent. The worker offers every third turn to follow-up work during a
backlog and uses idle turns whenever possible. A renewable lease and change
counter protect the result. Three failed attempts pause a target until new
evidence arrives. Model admission delays do not consume attempts.

For accepted tasks only fresh actionable evidence can initiate completion.
Reuse the scheduled selector, independent verifier and commit checks. Re-read
the original proposal, task version, assignee and evidence before committing.
Preserve the document comparison default. Explicit dismissals and expired
proposals stop receiving updates. No external actions or project brief edits
are triggered by this worker. See [outcome measures](PROACTIVE_INTELLIGENCE.md).

The deterministic lifecycle suite uses disposable PostgreSQL. The opt-in model replay
uses the same ingestion, extraction, validation and persistence on invented EN/PT timelines.
Set `MESSAGING_TEST_DSN` to a disposable database, `WORK_REPLAY_MODEL` to the smart model
and `WORK_REPLAY_BASE_URL` to its provider, then run
`.venv/bin/python -m pytest -sq tests/test_work_model_replay.py` from the orchestrator.
Each checkpoint prints expected and actual proposal kinds and actors. Compare the same
cases on both revisions; failures and unavailable providers should be reported separately.
The follow-up cases seed pending and accepted work separately. With the same
private gateway configuration, run
`WORK_REPLAY_ROLES=1 .venv/bin/python -m pytest -sq tests/test_work_roles.py`
to check the 46 English, Portuguese and Spanish cases. The live test reports
standalone ownership misses and checks the combined review on the quoted
example and attendance cases. The offline tests use scripted responses to
exercise evidence handling, disagreements and fallback behavior.

The replay adopts thread-level argument attribution from [MailEx](https://aclanthology.org/2023.emnlp-main.801/),
calendar decisions from [ProEvent](https://arxiv.org/abs/2607.17701), temporal updates and
abstention from [LongMemEval](https://github.com/xiaowu0162/LongMemEval), and the database
outcome approach of [τ-bench](https://github.com/sierra-research/tau-bench). Its score is
specific to these local fixtures. Set `WORK_REPLAY_TRACE=1` for per-stage decisions on the synthetic cases.

Proposal context searches native proposal text, graph-projected payload fields and
current evidence from matching conversations. Migration 0116 indexes the stored
proposal text vector. References shared by multiple proposals are searched once per
target and reference kind. Graph visibility and the final text match
are checked before the 60-result limit. The `proposal_context_loaded` diagnostic
records result count, input conversation count and elapsed milliseconds.

### Model admission and graph latency

Async jobs and summaries check for due work before joining the background
queue. Learning workers release their model slot after inference, before
the guarded database write. The run lease still protects the write.
The progress observer reports slow database stages starting at one second.
Evidence checks, knowledge saves and the final commit have separate stages.

Migration 0119 reuses plans across graph checks within a database session.
Each check reads current owner, grant and dependency data. Only active
contradictions trigger an access check for a challenge. Contact context
ranks distinct linked records by date and tests associated links until
eight readable records are found. A revoked link consumes no result slot.

Every five minutes the observer drains process-local counters. The first
sample after startup may cover a partial interval. `database_costs` counts
instrumented learning SQL calls by operation and worker, including failed
attempts. The P95 is the upper edge of a power-of-two millisecond bucket.
`model_seconds` records client request durations, idle wall time and time in
the admission queue. Concurrent requests and waiters can overlap. These
numbers do not measure GPU usage.

The existing 15-minute coverage snapshot groups outstanding parts by kind.
Starting with the second snapshot, throughput reports signed changes in
total, processed and remaining counts per owner and lane. Revisions and
changes in eligibility can affect these deltas. A ready queue with unchanged
processed count and success timestamp across samples emits
`ready_without_progress`. Compare it with the active stages and run cutoff
before diagnosing a stalled worker. System log exports include the frontend
commit and the service commits available from the version manifest.

### Calendar and queue recovery in 0120

Provider sync collapses overlapping pages by occurrence ID within a calendar
and rejects older timestamped changes. A series can contain many independent
occurrences. A sync count measures occurrences seen. A source revision can
itself yield multiple text parts. The existing meeting trigger compares the
normalized meeting content independently of provider watermarks.

Migration 0120 gives pending superseded and cancelled event parts explicit
skip receipts. New event revisions apply the same check to the previous
revision and to a newly cancelled head. Restoring an event creates eligible
work again. This leaves source evidence, brief routing, commitments and
historical knowledge intact. Coverage includes these receipts in processed
parts and breaks them out under calendar_skips. The calendar_backlog probe
counts pending revisions, occurrences, series and part sizes per provider.

Knowledge-only analysis omits work tasks and proposals. Scheduled work
keeps those checks. Once the source seeder finds no new work it waits one
minute between maintenance passes. Queued learning and summary workers
check admission in memory between database polls. A project brief enters
its model session only after a successful database claim, so empty polls
during a retry delay cannot withdraw the waiting request.

### Validation repair and replay in 0121

Each analysis keeps its context lookups private to one owner and batch. After
extraction passes schema, deferred-reference and citation checks, a rejected
reconciliation gets one repair using the original candidates. A failure during
extraction still repairs extraction. Reconciliation, controller validation and
commit-time currentness checks remain mandatory. The snapshot expires on return,
including when work splits or leaves the worker.

Migration 0121 gives paused model and validation failures one additional
single-part attempt. It keeps existing receipts, live leases, deferred evidence
and calendar skips intact. Review failures have separate receipts and appear in
`review_errors` alongside first-pass `errors`. Request rejections include the
stage, input estimate, budgets, HTTP status and recognized provider parameter
and code when available. Raw provider error bodies stay out of these fields.


### Citation recovery in 0122

Each extraction and reconciliation request restricts citations to the supplied
source references and their corresponding span indexes. Knowledge-only requests
exclude spans below the eight-character minimum. Short replies remain usable for
event and completion checks. The controller still verifies the original text
and reference at both stages. The system log records the reason for rejected
evidence, stage, attempt and numeric span or quote details. Migration 0122
requeues paused invalid-evidence failures for one isolated attempt and retains
deferred work, live leases and successful receipts.

### Review recovery and mobile delivery in 0123

Scheduled extraction and reconciliation restrict short citations to
event and completion findings in the output schema. Migration 0123
groups already-due review retries for request and output limit failures
up to four parts per call. The retry budget is unchanged. Subsequent
splits still persist, and an isolated part starts a separate batch.

The mobile reader selects pending keys before graph projection and
resolves only the selected assignee names. Event drafts use one grouped
media lookup. The server records list duration, row count or error type
and SQLSTATE for each section. The mobile screen displays each successful
response immediately and offers retry after a failed or timed-out read.

### Recovery and graph context in 0124

The one-time migration groups due provider failures from the previous
replay into batches of up to eight for both extraction and review. A failed
group still splits durably before any individual retry budget is spent.
When an older run has no fresh work, spare turns alternate between both
retry queues. A skipped calendar part cannot keep waking a completed run.
Review receipts and extraction receipts stay independent.

Find candidate proposal decisions by proposal key before searching their
citations. Shortlist matching entity names and linked contact identities
before resolving graph labels. Rank linked claim keys before reading the
first twelve visible claims. Final results still come through the viewer's
graph access and currentness checks. Scheduled assignee choices use the
opaque IDs in the fitted model context.

### Muse Glimmer verification calls

The shared provider policy maps absent, none and minimal effort to low for Muse
Glimmer and maps max to xhigh. Explicit low, medium, high and xhigh pass through.
Short strict calls such as attendance, task completion and work review retain
their first output budget. If the provider returns `finish_reason=length`,
retry the same evidence and schema once with twice the allowance, targeting
at least 4,096 and at most 8,192 tokens. The available context, prompt usage,
margin and configured or learned provider caps can reduce this target. Skip the
retry if no additional room remains. Both sends use normal model admission.
Discard partial JSON even if it parses. The `length_retry` event identifies the
operation, token limits and finish status. A stop still requires schema and
controller validation. This policy excludes tool calls, deliberately truncated
text, and the main scheduled intelligence schema with its own recovery policy.

### Bounded model recovery and graph reads

Reconciliation uses low reasoning effort and balanced groups of up to eight
candidates, with smaller groups when the configured output budget falls below
2,400 tokens per candidate. This is a sizing heuristic. The response schema
limits the result to the group's size plus the existing allowance for an
overlooked project. On output exhaustion, split multi-source extraction or
multi-candidate reconciliation immediately. Singletons retain one compact
retry. The `output_limit` event records stage, width, time and recovery action.

Project link deduplication, proposed-task completion and pending review lock
only the pending owner row in `intelligence_proposals`. All three read the
visible graph projection and recheck status on the locked row. Migration 0126
checks the proposal, target, active decisions and citations in one dependency
walk. Embedded references retain their own visibility checks. Only assertion
heads require version and participant traversal. Task context checks ordered
candidate pages until 80 visible records are available or the candidates run
out. Assignment lookup time appears separately as `context_task_assignments`.


For scheduled extraction, ready parts include arrivals waiting for the next
slot. The eligible count includes only ready parts covered by an unfinished
run that is due. The stalled-work warning requires eligible parts in both
samples with no processing progress between them.

### Auditing repeated archive scans

From the repository root, stream the audit into a separate process in the running
orchestrator. Use a host with one account or set REPORT_OWNER in the container
process to select the account explicitly.

```sh
ssh YOUR_SERVER 'docker exec -i -w /app mem-orchestrator python -' \
  < scripts/learning-query-audit.py > learning-query-audit.jsonl
```

This samples the deployed code. It reads a saved wait, a proposal, contact links
and context for up to six recent message sources. The database transaction is
read-only. Validation uses unlocked reads. No model or queue worker is invoked.
The script reports each named context operation and individual saved-wait and
reanalysis statements. Each table's pair in `scans_and_rows` gives sequential
scan count and tuples read in the current transaction, including nested function
work. With PostgreSQL statistics enabled, this separates repeated small scans
from one large scan without mixing concurrent workers into the totals.
An operation taking at least 200 ms, scanning a table at least 100 times or
reading at least 100,000 tuples sequentially triggers one more execution with
a filtered plan. Each statement has a six-second timeout. Check for skipped
probes and errors even when the script reaches `finished`. Sample coverage
depends on available records. Background writes, triggers and invalidation
workers remain outside the replay.

For graph origins that supply a JSON key to an archive lookup, resolve the key
before probing the indexed native table. Check actual row-security plans and
compare visible records, ordering and limits. The disposable PostgreSQL test
`tests/test_graph_archive_plans.py` exercises both saved questions and proposal
citations as a non-owner. It checks plan shape instead of wall-clock time.

### Scoped recovery after changing generation budgets

In the updated orchestrator, run `python -m scripts.recover_learning_failures
--before <UTC-timestamp>` with a fixed cutoff from before the rollout. This
previews counts in a read-only transaction. Set REPORT_OWNER explicitly if
there are multiple accounts. Add `--apply` to execute the same checks with
receipt locks. Only paused nonhistorical output or invalid-request failures
with a matching successful extraction receipt are removed. A review has
its own receipt and remains independent. Eligible paused output failures
get one more single-part attempt through scheduled intelligence. Existing
automatic retries, calendar skips and unrelated failures are left alone.
Reuse the same cutoff when checking progress so later failures stay separate.
