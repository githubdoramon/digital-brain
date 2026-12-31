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
- Ordinary actions such as accepting, dismissing, pinning, requesting a checklist,
  editing and marking useful are recorded separately. An edit preserves both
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
