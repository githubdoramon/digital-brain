# How incoming evidence affects ongoing work

**Architecture decision.** Use project briefs to learn how Brain should maintain
ongoing work. When meeting preparation becomes the second consumer, extract the
operations both need. Keep each consumer responsible for what matters to its
subject and what actions are allowed.

## Original boundary

Source revisions and graph relationships already serve multiple features.
The web trial owns its own arrival queue, candidate selection, model review,
private project copies and replay. See [the trial behavior](SCHEDULED_INTELLIGENCE.md#project-brief-trial)
and the implementation in [evidence](../../project_brief_evidence.py),
[review](../../project_brief_model.py) and [trial processing](../../project_brief_trials.py).
Scheduled intelligence also consumes a separate queue for targeted reviews
of existing work between scheduled runs. See [context changes](SCHEDULED_INTELLIGENCE.md#context-changes-between-scheduled-runs).
Historical learning retains its knowledge-only policy. The [Proactive Brain trial](PROACTIVE_TRIAL.md) implements the shared flow in private trials.

## Start with the evidence

A single revision can affect zero, one or several subjects, even when none
belongs to a followed project. A task may need attention without having a
worknote. A **worknote** is the short, editable account of an ongoing subject
that Brain maintains when continuity is useful. It links to canonical records
and captures what changed, what needs a decision and what is ready to use.

| Stage | Shared responsibility | Subject-specific responsibility |
| --- | --- | --- |
| Capture | Identify the owner, source, revision, effective time and arrival time. Suppress unchanged content. | Describe which fields constitute a meaningful revision. |
| Discover | Gather bounded, readable context once per revision. Consider direct links, replies, dependencies and semantic matches. Record why each candidate was considered. | Supply relevant relationships and current needs. Allow candidates outside the project hierarchy. |
| Assess | Check each candidate independently against its current version. Require evidence for the connection and the claimed change. | Decide which facts, commitments or unresolved questions changed. |
| Prepare | Evaluate useful work separately from factual changes. Record the evidence and intended outcome. | Choose whether to stay quiet, prepare or revise a private artifact, or raise a decision. |
| Apply | Validate ownership, source validity, target version, edits and pins. Record the outcome per target. | Enforce the action policy for that subject. The trial writes only to trial copies. |

Discovery may nominate several candidates without creating permanent links.
A model request may batch assessments. A rejected project must never suppress
an independently relevant meeting or task. One failed assessment must be
retryable without repeating successful work for other subjects.

## Example across subjects

A meeting agenda says “Discuss tester onboarding.” A project commitment calls
for an introduction by Friday. The existing introduction task is still open.

- **Meeting.** Prepare talking points and link the existing introduction draft.
- **Project.** Keep the Friday commitment unchanged. If a draft is missing and
  the audience and scope are known, prepare one for both subjects to reference.
- **Task.** Keep it open. An agenda and a draft prove neither delivery nor acceptance.

If the meeting is cancelled, retire preparation specific to that occurrence.
Keep the introduction and its deadline unless separate evidence changes them.
If a later email confirms delivery, reconsider the task and project even if
the meeting is no longer active. Each outcome follows its own evidence.

## Evidence, corrections and replay

- Preserve the distinction between original evidence, inferred state and
  prepared artifacts. Assistant text and generated worknotes cannot corroborate
  their own claims. A user decision in chat can be evidence. Exploration alone
  does not establish a commitment.
- Keep discovery hints separate from proof. For example, a shared participant
  can nominate Wide for review. A Fermah onboarding exchange needs independent
  support before it can change Wide. Prior generated entries cannot supply it.
- Record correction scope explicitly. Rejecting a message for one project
  leaves other subjects eligible. A conversation-wide exclusion also applies to
  future messages in that conversation. An assignment establishes relevance,
  never completion or permission to act. Trial corrections stay in their trial.
  Any future reuse outside it requires an explicitly broader user decision.
- Generate at a fixed cutoff and queue later arrivals. Incremental review can
  discover new subjects. Regeneration produces a diff against the saved version
  and preserves edits and pins. Missing evidence alone settles no question.
- Track outcomes by account, source revision, target and review scope. Recheck
  access on replay, supersede obsolete revisions and preserve later decisions.
  Reuse stable item and artifact references so retries cannot create duplicates.
  Historical learning retains its knowledge-only restrictions.
- Keep enough private history to answer why a subject was considered, what
  established the connection, what changed and which work was prepared.
  Keep evidence text and personal identifiers out of external telemetry.

## When to extract the shared operations

Use meeting preparation to verify that discovery can reach a meeting without
a project, a single arrival can yield different outcomes across subjects, and
a correction can replay one assessment without duplicating a shared draft.
Extract the common behavior demonstrated by both consumers. Keep project
sections, meeting agendas and task completion rules in their respective domains.
This decision leaves storage layout, app presentation and the Brain/SamwiseOS
responsibility split open.
