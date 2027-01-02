# Proactive Brain web trial

Open **Proactive Brain** at `/proactive`. Stop any previous project trial first.
Start once per owner, in the browser timezone, and close the page. The existing
project brief worker services the trial. A stopped trial retains its private history
until deleted. Stopping invalidates the lease. A request already in flight can
finish but cannot publish. Apply migrations through 0159. Keep the current trial
running. Migration 0158 requeues active jobs that failed the old trial-wide
readability check. Unrelated failures retain their existing retry state.

## Durable flow

1. The trial subscribes to the revision inbox at start. The worker reconciles
   Top of Mind in a separate repeatable-read transaction every 30 minutes or
   on refresh. Its background scan removes the snapshot display cap and does
   not run the optional coverage report. Each changed canonical record gets
   an independent review. Pending proposals supply context only. A record
   leaving the selection is suspended without assuming completion.
2. Current arrivals are routed by identity, prior evidence, membership and
   indexed term overlap. An explicit reply can reach subjects and cards
   citing the parent even when no words match. Direct links are retained alongside up to five text
   candidates. Weak matches also get a standalone assessment. Historical
   imports and identical meeting updates cannot trigger new assignments.
   Project reviews read the existing bounded project evidence package.
   The controller checks owner access, trial lease and version, and citation
   indexes. Related subjects can share an artifact. One review can fail or
   be replayed independently.
3. [Shared work decisions](PROACTIVE_INTELLIGENCE.md#shared-evidence-and-decisions)
   ask one routing question per eligible subject. OpenChoice predicts
   `skip`, `review` or `uncertain` and supplies the selected probability.
   A reason to update existing work or change a future check counts as a
   reason to review. Muse receives the independent evidence without this vote.
   Intake starts in shadow mode. Batch screening groups up to four untouched
   knowledge items or topics with one question per item and one shared
   dependency set for evidence withdrawal. Large batches split before
   sending. Single inputs over 12,000 bytes, errors, uncertain votes and
   missing probabilities always go to Muse. Project initialization, corrections,
   changes, discoveries, retries requested by the owner and explicit reviews
   go directly to Muse. A changed batch input or calendar day gets an
   independent review and is excluded from paired measurements.
   Writing is a separate background job. There is no model-facing mutation tool.
4. The next review follows the model's suggested delay or defaults to a day
   for dated items and a week otherwise. Dated reviews also consider the
   48-hour and 4-hour preparation windows. The worker prioritizes refreshing,
   writing, manual reviews, automatic research and due retries. Arrivals
   and changes take priority over first reviews and periodic checks, even
   after a long backlog. When both queues have work, four completed current
   reviews reserve a turn for background work. The counter belongs to the
   trial and survives restarts. A deferred call consumes no turn.
5. A plan can update the worknote, request distinct private deliverables,
   propose an owner task change and identify a public information gap. The
   model supplies private retrieval terms separately from any public query.
   Before writing or checking a query the worker searches active subjects,
   indexed messages and recent event, chat and document revisions. It checks
   current readable sources and respects exclusions. Proposals supply context
   only. This is bounded retrieval. Missing hits cannot prove an issue is open.

## Research and monitoring

- New research runs automatically. The trial continues while the page is
  closed. **Research** shows the purpose, query, last result and next check.
  Change a query to redirect the search or dismiss it to stop. Changing it
  invalidates queued findings and drafts from its previous generation. Old
  unapproved proposals and searches paused with a subject stay paused until
  restarted. No external message, live task, calendar or project edit follows.
- A separate model pass checks the exact query with the private evidence and
  current owner correction. The controller rejects malformed terms, owner
  names and long numeric strings. Only a public information gap can proceed.
  The check is probabilistic. Review skipped or inappropriate searches in
  Activity. If the private records already answer a one-time question,
  the worker reviews those records for useful work without a web request.
- Tavily receives the screened terms and ordinary search parameters. The
  configured private model gateways receive the context. The worker inspects
  up to five results with snippets and, when available, up to 2,600 characters
  of page content each. It does not navigate returned links. A finding cannot
  request another search. The assessment and resulting artifact must cite
  a current public finding and the exact private subject. Without a material
  result the worker can stay quiet.
- Monitors check public web pages or news every 12 hours. The worker also
  matches existing owner-scoped news from the last two days locally. News
  fingerprints suppress repeated stories. Web monitors compare returned
  excerpts so an updated page at the same URL can trigger review. This is
  polling of search results, with no guarantee of full site coverage.
- Complete results for the same normalized query and channel can be reused
  within the trial for six hours. The controller reserves a search in a short
  transaction before dispatch. `PROACTIVE_SEARCHES_PER_DAY` defaults to 100
  per trial per UTC day. Zero disables new dispatches. Failed dispatches
  count. HTTP retries and key rotation are part of one dispatch. Deferred
  jobs become eligible at the next UTC midnight. Terminal monitor failures
  retain a future check. Search and inference run outside transactions.

## What reaches the owner

- **Prepared** holds copyable work such as prompts, comparisons, checklists,
  briefs and first-person drafts. **Decisions** requires an unresolved owner
  choice, alternatives and a recommendation. **Task proposals** holds only
  trial copies. An update must cite one owner-assigned task. The worker
  never calls the live proposal, todo, calendar or messaging write paths.
  Summary-only suggestions and promises to prepare something do not qualify.
  If a draft lacks the deliverable or its public and private support, the writer
  gets one repair within the same two-attempt limit. The reviewer must find
  usable work. A suggested next step alone is insufficient.

- The writer can decline an opportunity. It receives the owner's contact name
  and aliases, task assignment, source direction, corrections and existing
  work. Up to three cited message or chat revisions bring in the first
  three and latest three later turns each, in message time order. Absence of
  a reply in this sample cannot justify a reminder.
- The controller validates complete writer output after generation. Titles
  allow 180 characters, summaries 1,000 and bodies 8,000. The separate message
  limit stays at 500. The writer schema leaves these strings unconstrained
  during decoding so a field limit cannot force a sentence to end early.
  A field overflow or exhausted generation budget gets one retry, then an
  incomplete outcome. Existing saved cards are unchanged.
- At write time, refresh up to 20 related cards, prioritizing the update
  target and shared source revisions ahead of other work in the same group.
  Include the full update target and previews of other cards, including
  dismissed and pinned cards. Sharing a source or project is a
  retrieval hint. Separate outcomes from one meeting can warrant separate work.
- The worker retrieves original graph evidence at intake and refreshes it at
  write time. It can include up to eight records from direct links and up to
  two related projects combined. Changes to the specific underlying issue
  need citations for the request and its later answer or correction. A single
  source cannot serve as both. A retirement must match an original citation
  of the target. Manual edits, pins and dismissals remain protected.
- The cheaper model can withhold a new card when all scores reach 0.95,
  the candidate repeats evidence, the outcome duplicates existing work and
  resolution is unchanged. This shortcut never edits an existing item or
  handles a requested checklist. Otherwise a second smart-model pass reviews a proposed card for the owner's role,
  sender, audience, fresh reason, supporting evidence and duplicate outcomes.
  It separately judges what the card adds beyond its cited content. An open
  question can remain open while a paraphrase of that question is withheld.
  Exact copies of cited passages are blocked regardless of sender. A useful
  transformation such as a checklist can reuse existing facts.
  Only a new outcome or a material revision of the exact selected card can
  pass. The controller checks cited indexes, the named recipient list against
  the owner and the target's status and version. Unknown owner identity
  suppresses outbound drafts. No message is sent.
- Show a short summary and keep the artifact and citations separate. Copy
  copies the artifact alone when present. **Create checklist** queues a
  private revision of an offered card using the original evidence. An edit
  pins the card and clears the generated presentation. New and historical
  artifacts can be expanded inside the card.
- A missing incoming citation blocks the arrival's effects and records
  `uncited_arrival` for review or replay. The completion log includes the
  outcome code and number of conversation turns retrieved. Inspect the
  private activity view for evidence and compare false positives and misses
  before changing the quick-review confidence threshold.

## Measuring intake routing

Leave `DECISION_MODEL_INTAKE_SKIP_THRESHOLD` unset for measurement. During
shadow mode even a 100% skip gets a full review. The existing trial can
continue running. Manual replay bypasses this experiment. In Activity open
**Review details** to compare `axes.routing`, `scores.routing` and
`routing_outcome`. Feedback exports retain the routing signal for new
activity and work, including research and monitoring proposals.

Run this from the repository root with a single System Logs text export.
The report reads only completed `[work_decision] stage=intake_v1` events and
prints aggregate counts locally.

```sh
python3 backend/orchestrator/scripts/intake_report.py /path/to/system-logs.txt
```

- `shadow_reviews` counts automatic intake comparisons, including fallbacks.
  Each threshold simulates bypassing one Muse assessment for an explicit
  scored skip, reserving the same audit sample as live operation.
- `potential_misses` counts proposed work (including retirement), resolution
  findings, note updates and follow-up checks. Each review counts once, in
  that order. `unverified` includes unsupported evidence. Inspect those
  separately. A proposal can later fail writing or be dismissed.
- Check examples of useful work and reported misses as well as quiet traffic.
  A sample containing only irrelevant inputs cannot establish skip safety.
  The report covers the export window. Repeated or overlapping exports
  should be analyzed separately.
- After calibration, an explicit finite threshold above 0 and at most 1
  enables skipping for that score or higher. Missing, blank or invalid values
  retain shadow mode. Eligible jobs with IDs divisible by 20 always receive
  a blind Muse review. The report separates live skips and audit outcomes
  from shadow comparisons. Removing the setting returns to shadow mode.
  Candidate duplicate suppression keeps its independent 0.95 threshold.

## Evaluation and recovery

- Use **Activity → Searches and findings** to inspect actual queries, guards,
  source excerpts, relevance and the research goal. **Preparation reviews**
  shows attempts, reviewer explanations, missing evidence and kept work.
  Use **Give feedback** on any result, including withheld suggestions in
  Activity, or report a miss from the feedback inbox. Evaluate whether the
  actual deliverable saved work and compare that with skipped work and
  unnecessary interruptions. Counting published cards alone misses both.
- System logs use `[proactive]` stages `investigate`, `research` and
  `discovery` for context counts, partial reads, disclosure decisions,
  pages, new hits, cache and budget outcomes, and follow-on work. Use
  `[work_decision]` stages `repair` and `publish` to see the form, attempts,
  research involvement and saved outcome. Query text, evidence, page content
  and reviewer explanations belong only in the private trial and feedback.

- Listing and viewing a trial use read-only repeatable-read snapshots.
  A denied input or subject discards the snapshot and triggers a new check
  under the trial lock before recovery. The web page retries a transient
  server error once after three seconds for reads only. Use `[proactive]`
  events `page_evidence`, `page_loaded` and `page_failed` to distinguish
  validation cost, total read time and the failing code location.
- Job context loads use a read-only snapshot and verify the worker lease.
  On publication, check the existing evidence before taking the trial lock.
  Under the lock, recheck lease and version, validate newly remembered packets
  and recheck any denial before quarantine. Normal feedback reads need no
  trial lock. Controls validate before locking and check for intervening
  trial or lease changes. Worker and control writes that preserve the trial
  key use `FOR NO KEY UPDATE` so new arrivals can check their foreign key
  while those writes are in progress.
- Relevant news must cite both the current discovery and the exact tracked
  subject. A missing citation gets one targeted reassessment. If still
  unsupported, the result stays in Activity as `uncited_discovery` without
  updating the worknote or preparing anything. Check `stage=citation` for
  the missing group on each attempt.
- Inspect **Following** to correct or pause a subject. **Wrong subject**
  excludes that revision from the selected subject, clears the affected note,
  retires unpinned work based on it and requests a fresh review. Other
  subjects remain eligible. The correction stays within the trial.
- **Activity** retains the incoming source, routing hints, model choice,
  confidence when available, reasons, opportunities, citations and outcome.
  Replay uses current state. Replaying a successful write or search asks for
  a fresh assessment without directly duplicating the action. Mark useful
  work or dismiss it to retain feedback. Editing pins the draft.
- The worker retries failures with backoff, retaining terminal failures
  after three attempts. Refresh keeps retrying. **Retry failures** includes
  inbox failures and leaves ongoing automatic retries alone. The queue
  breakdown groups due jobs by trigger and subject type, with age and retry
  overlap. Hourly additions include future jobs. Preparation totals count
  finished writing jobs including decisions and updates. They can exceed
  the number of visible cards. Activity can show only preparation or
  outstanding job failures and retries. Routing failures appear in the
  failure breakdown before a job exists.
  Reading the feed or processing a review isolates unavailable
  evidence within the existing trial. Affected jobs and cards stay private,
  including edits, approvals and pins. They cannot be replayed, retrieved as
  related work or used for searches. Affected notes lose generated content
  while corrections, exclusions and pauses survive. Active subjects get a
  fresh review with currently readable inputs. Stopped trials never enqueue
  reviews. New jobs track input references beyond the citations selected by
  the model. Older jobs rely on their saved context, requests and citations.
  Restored access permits new use after validation. Historical cards stay
  hidden. Physical deletion of an intelligence source keeps the existing
  trial erasure rules. Missing account scope still blocks access.
- Filter logs for `[proactive] evidence_denied` and `[proactive] evidence_recovery`.
  The first groups failures by stage, input kind, reason and dependency kind.
  The second counts affected inputs, suspended subjects, hidden jobs and work,
  cleared notes and fresh reviews. For local investigation, the owner-scoped
  trial's `project_brief_inputs` rows retain `withheld_at`, `withheld_reason`
  and `withheld_dependency` until a fresh lookup reuses the input. Message
  content, account identifiers and record identifiers stay out of these logs.
- Filter system logs for `[work_resolution]` to inspect lookup yield by
  evidence path, time spent, explicit reply routing, stale proof and committed
  results. Lookup counts describe candidates, not verified completions.
- Filter `[work_decision]` by stage. `vote` records selected labels, scores
  and routing reasons, with batch timing on `batch`. `smart` separates
  successful assessment, writing and review latency. `request` distinguishes
  timeout, transport, HTTP status, JSON decoding and invalid answers.
  The shared `DECISION_MODEL` selects the served alias. When unset or blank,
  quick reviews report `unavailable` and the normal review path continues.
  For gateway rejections, `[decision] gateway_rejected` reports only
  allowlisted codes and parameter names. No response text is logged.
  `writer` records form and reason for declining. `review` records the independent actor,
  audience, voice, contribution and verdict. Activity retains the same
  labels. Older combined voice and audience failures remain combined.
  `compare` records agreement for detailed questions. `intake_v1` pairs
  the routing prediction with the independent outcome after commit.
  The trial routes eligible jobs whose ID is divisible by 20 to a blind
  second opinion (`quiet_audit` or `duplicate_audit`). Check the fraction
  of audited skips where Muse proposed work and whether it survived
  `publish`. Compare `feedback` actions such as useful, dismissal, edit
  or checklist request by original score and route. Published outcomes
  and feedback carry the relevant labels without requiring user, source
  or conversation identifiers. The audit sample can be small. Model agreement
  measures consistency, and a dismissal alone does not establish error.
- Filter system logs for `[proactive]` and `[top_of_mind]`. Compare due
  counts, oldest age, fan-out, screening rates, stage, attempt, latency,
  SQLSTATE and validation category. The inbox counts unprocessed source
  revisions. Due counts individual jobs and can increase after an arrival.
  Private reasons and contents remain in the authenticated trial view.
- To evaluate, compare useful and dismissed work with independent opportunities
  from the same time period. Inspect quiet assessments and missed connections.
  Recheck late replies, cancellations and edits against existing work.
  Provider-free tests live in `tests/test_proactive.py` and the clean graph
  rehearsal exercises the durable flow with synthetic records.
