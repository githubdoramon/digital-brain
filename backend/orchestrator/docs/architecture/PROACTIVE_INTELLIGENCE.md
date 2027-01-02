# Proactive intelligence

**Brain should reduce how much the owner has to remember, coordinate and do.**
Given a change in the owner's life, recognize what now needs attention, do useful
preparation before being asked, and close the loop when the situation changes.
Success includes keeping quiet when the work is already handled.

See [feedback and private evaluation cases](FEEDBACK.md) for recording and reviewing outcomes.

## What good assistance looks like

| Incoming context | Useful response | When to stay quiet |
| --- | --- | --- |
| The owner promises to choose equipment for someone | Recall their relevant preferences, prepare a shortlist and a recommendation, and connect it to the commitment | A preference alone creates no obligation. Avoid duplicating an existing task. |
| A collaborator promises a deliverable needed for a deadline | Track the dependency separately from the owner's work. Prepare a follow-up when the deadline is at risk. | A casual promise with no stake for the owner needs no reminder. Stop when delivery is verified. |
| An upcoming meeting changes | Update the brief with decisions, unresolved issues and what the owner needs to prepare | Skip unchanged agendas and cancelled meetings. |
| A new message answers an open question | Revise affected work and retire stale suggestions with a link to the evidence | Do not resurrect dismissed work, overwrite manual edits or infer agreement from silence. |

These are target behaviors. Sending messages, making purchases and other
external commitments require appropriate authorization. Prepare a private
draft or a decision when the action itself is outside granted authority.

## Proactive web trial

[Proactive Brain](PROACTIVE_TRIAL.md) connects private continuous attention,
scheduled preparation, evidence changes and automatic public research. The existing live
intelligence worker remains independent.

## Shared evidence and decisions

`work_resolution.py` follows a specific request across owner-readable graph
edges. Given up to 12 original source revisions it retrieves candidates from
explicit replies, current saved-answer citations, proposal resolution evidence
and completion evidence on tasks that are still completed. It follows the
citations back to originals and returns at most 12 candidates. A citation for
an older revision cannot silently turn into evidence from a newer one. A
shared project, person or topic can suggest where to look. A change to a
record does not imply that every commitment mentioned in it has changed.

`work_decisions.py` asks the configured decision model independent, bounded
questions. [Trial intake](PROACTIVE_TRIAL.md#measuring-intake-routing) uses
one decision about whether deeper review would help. It compares with
independent Muse assessments by default. Detailed evaluations still cover material change,
resolution, the owner's next action, added value and duplication. For example,
the owner has already asked for a review. Rewording that request adds nothing
even if the question is open. An answer can settle the question while leaving
a separate obligation to implement the result.

The controller owns the consequences of each assessment.

| Consumer | Evidence required for a change |
| --- | --- |
| Saved question | The original exchange and a direct, later reply by the other speaker, with current version and visibility checks. A withdrawn answer can reopen the question. |
| New or pending proposal | Current citations, a later qualified actor or a linked original document, and the existing verification rules. If the cheaper model sees a settled request while scheduled review leaves the task open or uncertain, a direct assignee message can trigger an additional independent completion check. |
| Accepted task | The original manual-edit, assignee, actionability, time and version guards plus verified delivery. Document review retains its existing read-only default. |
| Private trial | Settling or reopening needs two dated, current original sources. Retirement also needs the matching unprotected card and version. A separate opportunity still needs a benefit for the owner. |

The cheaper model cannot close live work. Its votes on saved answers and
completion verification are measured alongside the independent primary
review. Only the trial uses confident votes to skip reviews. The trial never
writes back to the live graph. There is no global closed flag for a topic.

## What exists today

[Scheduled intelligence](SCHEDULED_INTELLIGENCE.md) reviews current sources at
05:00 and 19:00 Europe/Lisbon. It can propose work, review open items and
record verified completions. [Knowledge](KNOWLEDGE.md) supplies preferences and
evidence. The [project brief trial](EVIDENCE_AND_WORKNOTES.md) tests ongoing
preparation against private copies. Migration 0153 revisits linked pending
task and attendance proposals between scheduled runs. A new original source
can also trigger a completion check for a task accepted from a proposal.
Learning a preference can improve the explanation of an open suggestion.
It cannot create work or establish completion. Tasks created independently
still rely on scheduled matching. The web trial evaluates project and meeting preparation together.

## How to measure progress

Use a specific opportunity as the unit. Record what was knowable at the time,
who had the responsibility, when help would still have mattered, the least
intrusive useful action, and evidence of later resolution. Allow several
acceptable actions, including silence. A proposal is an intermediate result.

1. **Useful help delivered in time.** Of independently reviewed opportunities,
   how many received useful preparation, a timely decision or an authorized
   action before the owner had to handle them? Count misses, including cases
   where there was no proposal.
2. **Interruption cost.** Track unnecessary, duplicate, stale and misassigned
   suggestions and questions. Report acceptance among explicit decisions by
   kind, alongside pending and expired counts. A dismissal alone cannot tell
   us why a suggestion failed.
3. **Follow-through.** Track whether accepted work was completed, whether
   changed plans updated existing work and whether verified delivery stopped
   reminders. Completion alone cannot establish that Brain caused it.
4. **Trust.** Audit wrong-person actions, unsupported claims, ignored manual
   corrections and unauthorized side effects. Keep these separate from
   usefulness and treat them as release blockers.

Run `python -m scripts.proactive_outcomes` in the orchestrator for a read-only
installation-owner baseline. It returns counts only. The cohort covers
proposals created in the preceding 30 days and their current status. Older
pending items are counted separately in the over-seven-day measure, which
overlaps the cohort. Completion evidence covers a separate rolling period
and can overlap accepted work. Do not sum those totals. These are operational
indicators. The database alone cannot measure missed opportunities or time saved.

## Task relevance benchmark

Evaluate **whether a task should have been proposed at all**. Separate
who owns a commitment, whether any work remains, and whether the owner
wants to manage this kind of work. A correctly identified dependency may
deserve no interruption. A task may have been useful earlier in the day
and already completed before the proposal appeared. Sample accepted,
dismissed, expired and pending work plus matched arrivals that produced
nothing. Separate owner commitments, third-party dependencies and already
handled work. Blind the reviewer to the outcome, use only evidence available
at decision time, then compare with later decisions and corrections. Keep
private material local and use synthetic cases for repeatable model evaluations.

The report groups tasks by recorded assignee independently of reviewer basis.
For each visible task it measures the age of the oldest available citation,
whether the owner spoke in the cited messages and whether another owner
message was available after a citation but before proposal creation. Timing
cannot establish completion. For comparison it selects the latest processed
uncited turn of the same direction in that conversation within the preceding
two days. Counts are distinct within each group. A turn may match more than
one group. These are candidates for investigating missed work. No assumption
of a missed commitment or a negative label follows from the absence of a citation.

The synthetic work replay covers ownership, delegation, a separate owner
follow-up, partial progress, delivery before a proposal, delivery after a
proposal, attendance and dependencies. Exercise controller safeguards with
`tests/test_work_followup.py` and the graph release rehearsal. Model replay
is opt-in. Track owner work retained separately from dependency visibility.

## Next evaluation

Compare proactive work with the scheduled proposal baseline, including missed
opportunities, usefulness before the deadline and the cost of interruptions.
