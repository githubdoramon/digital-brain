# Proactive Brain web trial

Open **Proactive Brain** at `/proactive`. Stop any previous project trial first.
Start once per owner, in the browser timezone, and close the page. The existing
project brief worker services the trial. A stopped trial retains its private history
until deleted. Stopping invalidates the lease. A request already in flight can
finish but cannot publish. Migration 0156 is required.

## Durable flow

1. The trial subscribes to the revision inbox at start. The worker reconciles
   Top of Mind in a separate repeatable-read transaction every 30 minutes or
   on refresh. Its background scan removes the snapshot display cap and does
   not run the optional coverage report. Each changed canonical record gets
   an independent review. Pending proposals supply context only. A record
   leaving the selection is suspended without assuming completion.
2. Current arrivals are routed by identity, prior evidence, membership and
   indexed term overlap. Direct links are retained alongside up to five text
   candidates. Weak matches also get a standalone assessment. Historical
   imports and identical meeting updates cannot trigger new assignments.
   Project reviews read the existing bounded project evidence package.
   The controller checks owner access, trial lease and version, and citation
   indexes. Related subjects can share an artifact. One review can fail or
   be replayed independently.
3. The configured OpenChoice adapter screens routine work. Only a quiet
   result scoring at least 0.95 can skip further analysis. Standalone
   background knowledge can be screened eight records at a time. Ambiguity,
   missing scores, adapter failure and actionable cases go to the configured
   smart model. Project initialization, corrections, changes, discoveries
   and explicit reviews use the smart model directly. Writing is a separate
   background job. There is no model-facing mutation tool.
4. The next review follows the model's suggested delay or defaults to a day
   for dated items and a week otherwise. Dated reviews also consider the
   48-hour and 4-hour preparation windows. The worker prioritizes refreshing,
   writing, manual reviews and approved research. New initial work temporarily
   yields to arrivals.
5. The trial matches existing owner-scoped news from the last two days to
   topics and monitoring ideas locally. **Research** lets the owner edit the
   exact public Tavily query. Only approval schedules external searches.
   Research runs once and monitoring repeats every 12 hours. The provider
   receives the approved query and normal API parameters. The worker uses
   up to five results, suppresses repeated discovery fingerprints and
   assesses snippets against private evidence. Search results are untrusted.
   The configured model gateways receive private context as in brief reviews.
   Pausing a subject requires reapproval of its searches.

## Evaluation and recovery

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
  inbox failures. Evidence removal can invalidate the trial under the
  existing brief erasure rules. If access is lost, stop and start fresh.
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
