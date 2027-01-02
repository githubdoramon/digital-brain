# Feedback and private evaluation cases

## Giving feedback

- Use **Give feedback** on a Proactive Brain card, followed subject or completed
  activity, including a decision to stay quiet. The same action appears on
  proposed tasks, task updates and events in the mobile Proposed items screen
  and on pending visits in the web Timeline.
- Give a reason, describe what happened or paste what you would have used.
  The item stays unchanged. Use Edit only to keep a different working draft.
- If there is no item to point to, use **Report a miss** in the feedback inbox
  or Proposed items. Include when and where Brain could have noticed the need.
  These examples have no inferred source or model call.
- In the trial, flag unfinished work, missed context, wrong research or noisy
  monitoring on the affected card or activity. Search and downstream work
  carry the relevant planning, screening, writing and review call references.
  Each monitor check retains its own history. The default private export
  includes the research goal, query when shown, result counts, attempts and
  reviewer verdict where available. Raw page excerpts stay out of this export.
- Ordinary actions such as accepting, dismissing, pinning, requesting a checklist,
  editing, changing a search and marking useful are recorded separately. An edit preserves both
  versions. Actions can have many meanings and start unrated.

## Reviewing

Open **Review feedback** from Proactive Brain on the web at
`/proactive/feedback`. Filter by source, corrections, incomplete captures or
saved cases. Open an example to compare the original suggestion with your
changes. Use the overall outcome for product behavior, missing context or a
controller bug. For a model comparison choose one verified exchange, inspect
the actual input and answer, then describe what would be correct using only
information available in that input. A batch can include other items.
Selecting one call evaluates the entire request, including the other items.
Saving a review checks its revision and leaves the original feedback intact.

**Export feedback → Download JSON** collects all accessible entries matching
both inbox filters, including unrated feedback. Use **Reasons and corrections**
for a first review. Each `brain.feedback.v1` file includes the filters, download
time, case numbers, original suggestion text, edits, feedback, review and call
status. The default omits raw evidence, account and trace identifiers, and model
exchanges. Suggestion text and personal notes can still identify people.

The optional checkbox adds verified requests and answers. These can contain
unrelated private records from a batch. Partial or unavailable exchanges keep
their status only. The browser requests descending pages from `POST /feedback/export`,
rechecking access each time, and saves one local file after all pages succeed.
Each page reflects saved state at read time. No automatic upload or rating occurs.

**Keep as an evaluation case** requires expected behavior. **Download private
case** saves one reviewed JSON file after confirmation. The
`brain.private-case.v1` file separates observed output, actions and human
judgment from the optional model request. Outcome cases omit the request.
The file can contain private text, evidence and third-party data. Keep it
private and out of source control. For manual LangWatch comparisons, distill a
synthetic equivalent following [evaluation standards](../../../../evaluations/README.md).
Keep grading criteria and expected results separate from inputs. Nothing
automatically sends a case to LangWatch, scores it or modifies a prompt.

## Capture and retention

Migration 0159 stores owner-scoped examples and their capture queue in PostgreSQL.
The API accepts a target and displayed version, never a caller-provided gateway
ID. The server checks ownership, visibility and version, then snapshots the
item. Resolving a proposal records the action in the same transaction. The
inbox rechecks current visibility. Removing the underlying trial or proposal
cascades to its feedback. Withheld trial jobs and work lose their examples.
Delete feedback to remove that example and its exchanges while keeping the
source. Other examples, downloaded files, backups and gateway logs have their
own lifetimes. Saved examples persist beyond the gateway window.

Use the dedicated inference key in `LLM_API_KEY` and the separate read-only key
in `LITELLM_LOGS_API_KEY`. Retrieval uses only the HTTPS origin of
`LLM_BASE_URL` and disables redirects and environment proxies. Keys stay on the
backend. New inference attempts in the covered flows get random call and trace
IDs. The application stores references, request and result fingerprints and
stage information alongside generated work. A proposal keeps its initial batch
and latest linked pending review. Preparation jobs inherit earlier decisions.
An older item can have no call references. The inference gateway independently
stores content for its dedicated key for the configured retention period
(currently 30 days). Capture feedback before those records expire.

Saving feedback or an action queues the referenced calls. A background worker
leases one row at a time and releases the database connection before fetching
`/spend/logs/ui/{call_id}`. Temporary failures, including a 403 immediately
after inference, retry over about one minute. Use **Retry missing calls** after
fixing connectivity or configuration. The request fingerprint covers all
submitted fields. Output verification covers the consumed chat choices or
OpenChoice answers. Missing, changed, masked, truncated or failed exchanges
cannot be selected for model comparison. Gateway-internal retries can share
one record. No input is reconstructed from current evidence.

Check `[feedback] recorded` for the item kind, action and linked call count.
Check `[feedback] capture` for stage, endpoint, state, reason, attempt and retry
delay. A configuration failure means the logs key or HTTPS origin is missing.
Repeated 403 responses can indicate missing, expired or inaccessible records.
An input or response mismatch can indicate masking or a changed gateway format.
These diagnostics omit content, owner identifiers and credentials.

### Persistent 403 responses

Brain compares the requested call UUID to the gateway's returned
`x-litellm-call-id` and uses the returned UUID when present. After the last
403 it checks `/spend/logs/v2` for the original trace using the same read-only
credential and a bounded UTC time window. The `[feedback] detail_http=403`
entry includes the receipt comparison and trace outcome. An older reference
has receipt `unknown`.

- `same_credentials` means the inference and retrieval keys are identical.
- `trace_http_403` means the credential could not list the trace either.
- `trace_empty` means no calls were visible. Check which key made the original
  request, storage retention, and whether the gateway preserved the trace.
- `call_listed_but_denied` means the list includes this ID but the detail
  endpoint refused it. Check the gateway's detail permissions.
- `recovered` means a single alternative UUID was verified against the trace,
  original request and consumed answer. No alternate record is retained if
  either fingerprint fails or the gateway already confirmed another ID.

For a new deployment, use **Retry missing calls** to check an existing case.
The retry only reads gateway records and never reruns inference.
