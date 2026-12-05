# Top of mind in Digital Brain

The web app's **Top of mind** page builds a private, read-only snapshot for the signed-in user. It answers “What would I expect my assistant to remember to pay attention to, and why?”

## Running a snapshot

Select **Run snapshot** in the web navigation's Top of mind page. The authenticated web proxy calls `POST /mobile/intelligence/top-of-mind` with the browser's timezone. Brain reads the current records, citations and extraction coverage in a single repeatable-read transaction. Coverage reports the last successful scheduled cutoff, outstanding runs and failures, and work already registered in the current and historical knowledge queues. These counts exclude unqueued sources. Selection and grouping are deterministic. The run makes no model calls and writes no records. **Run again** replaces the displayed capture. **Save snapshot** downloads the JSON, including source references, selected record versions where available, and the capture time.

The calendar window runs through 15 days from today in the selected timezone. Birthdays use the same window and require an explicit close-friend or family relationship to a contact matching the owner's email. Open tasks may have any due date. Shared calendar records, legacy shared tasks and configured news topics follow their existing visibility. Projects, intelligence proposals and learned knowledge use the signed-in owner. Each source category admits up to 60 candidates per capture, and the coverage panel identifies categories that reached the limit. The snapshot groups items through explicit event and project links, preserving each individual obligation. Pending work proposals remain separately labeled. Learned claims show stored excerpts from current sources. Opening a citation reads the source on demand.

## What belongs

For knowledge and proposals, the snapshot ranks by the original dates of their supporting evidence. The page shows that date, and the saved snapshot keeps it separately from the time Brain recorded the finding. An explicit knowledge edit by the owner also counts. Import time, archive edit metadata and automated re-review do not establish renewed interest.

The initial freshness window for time-sensitive findings is 30 days. Older or undated findings need a current reason to surface, such as an upcoming linked event, an applicable validity period, or a proposed task with a future due date. Standing interests, preferences and dependencies can remain relevant indefinitely. Accepted tasks follow their actual status. Closure of the only linked project or event removes that context. A completed or cancelled task suppresses a duplicate learned request when the owner, description and original cited passage match and the closure is at least as recent as the evidence. All of these checks affect the snapshot only. A later reply with no extracted outcome or matching record may still need review.

| What Brain keeps track of | Evidence that admits it | What changes its relevance |
| --- | --- | --- |
| Work and decisions underway | An ongoing project, a planned project with a concrete next step, or a decision the owner is actively considering. Comparing two premises can qualify before there is a project or task. | A milestone, choice, pause or closure. Group tasks under their project when viewing the situation. |
| Commitments and things awaited | An open task, an evidenced promise by the owner, or a specific reply or deliverable the owner depends on. Keep who owes what to whom. | Completion, cancellation, a reply that settles the question, or a changed deadline. Mere silence leaves the obligation open. |
| Upcoming situations that need preparation | An appointment, trip, social occasion or deadline with a reason to prepare. An approaching birthday can qualify through an established close relationship, before a celebration is confirmed. | A preparation window opens, details change, the occasion passes or it is cancelled. Unfinished follow-up can have its own lifetime. |
| Standing interests and dependencies | An explicit interest or a current fact such as “Aurora uses Godot.” One direct source can establish the link. | A matching development, a user correction, or the end of the underlying dependency. It can stay available for matching for months without occupying today's highlights. |

People, places, tools and documents connect these situations. For example, a confirmed link to a daughter determines whose appointment a clinic message concerns. Locale and current location belong in a particular request when they affect interpretation or preparation. A frequently mentioned person, a GPS sample, or an unaccepted task proposal alone establishes little about what the owner needs to do.

## Build the first snapshot

1. **Start from current records.** Read owner-visible open tasks and their assignees, planned and ongoing projects and their links, upcoming events and relevant contact facts, explicit interests, and active knowledge with evidence. Read each record's state at capture. Save the capture time and source revisions for repeatable comparison. A first capture today supports replay from today forward.
2. **Reuse what Brain has already extracted.** Include current knowledge about decisions, dependencies and open questions, even without a task or project link. Read scheduled intelligence's reviewed work proposals alongside their current dispositions. A pending proposal can explain a possible obligation. Accepted work takes its status from the task or event, and a dismissal or completion must be respected. Use the stored citations for drill-down. Build the first snapshot without another extraction pass over messages.
3. **Produce one entry per situation.** Give it a stable ID, a plain-language description, its state, why it matters to this owner, linked entities and dated source references. Include timing or a condition that would change the situation when known. Use canonical IDs to group a task with its event or project, and retain the evidence for each distinct obligation. Manual corrections and newer authoritative status take precedence. Revised or deleted supporting evidence triggers recomputation.
4. **Render it for review.** Show the situations deserving attention now and a compact list of standing subjects Brain is following. Prioritize a nearing preparation date, a blocking dependency, a user pin or a material change. An undated commitment remains discoverable while quieter. Include extraction coverage as of capture, distinguishing pending or failed processing and knowledge-only history. Review one date with three questions. What is missing? What feels overemphasized? Which source led Brain to a wrong conclusion?

If the owner identifies a missing situation, trace that example through the existing pipeline. Check whether the snapshot omitted a stored finding, whether the source is awaiting processing, or whether the extractor processed it without retaining the relevant signal. Inspect the specific message and nearby replies only when needed to distinguish these causes. Repeated extraction misses inform a change to the existing current-evidence pass. Historical knowledge-only receipts do not establish coverage of work commitments.

## How new information reaches SamwiseOS

Brain maintains the standing subjects and their links. On a new private record, first match stable IDs, conversation or event links, then use bounded text retrieval for ambiguous matches. New private evidence can also introduce a situation. For public feeds, index subjects such as Godot once and match each deduplicated story against that index. Retrieve private evidence only for matching subjects. A clock can activate a preparation window or a promised reply date even on a quiet day.

For each material change, Brain can assemble one request. The triggering evidence supplies SamwiseOS's `input.raw_content`, source and timestamp. Its existing `context` field carries the relevant situation, why it matters, linked evidence, applicable preferences and prior actions or deliveries. The host resolves private source references. Brain owns state, visibility, delivery and deduplication. SamwiseOS owns the planning pass when one is warranted. Its current event extractor is oriented toward life changes. Informational heads-ups are a distinct use to verify before routing them through that path.

For example, here is the proposed context portion of a request triggered by a Godot announcement. The IDs and excerpt are illustrative. Delivery history comes from Brain's records.

```json
{
  "situations": [{
    "id": "s1",
    "summary": "Aurora uses Godot",
    "state": "current",
    "related_entities": ["project:aurora", "subject:godot"],
    "evidence": [{"ref": "document:d1", "excerpt": "Aurora is built in Godot."}]
  }],
  "prior_deliveries_for_this_development": []
}
```

The announcement itself travels in the request's input. That dependency is sufficient to explain personal relevance. A different example is the clinic promising to send the preparation form for a daughter's appointment. The appointment and the outstanding form belong together. When the form arrives, the wait closes and the form stays linked to the appointment.

## Build order

1. Review an actual capture from the Top of mind page. Use its evidence links and coverage to investigate the first concrete omission or irrelevant inclusion.
2. Rebuild from a second capture. Inspect what appeared, changed and disappeared, including a resolved wait and a standing subject that had no activity. Introduce persistent derived state and incremental updates once those transitions are understood.
3. Produce the exact SamwiseOS request for one material change and inspect it beside the two snapshots. Those reviewed inputs are the starting fixtures for separate retrieval and decision evaluations.

**Implementation references.** Brain already has batch-driven [related context retrieval](../../intelligence.py), [project and evidence traversal](../../intelligence_graph.py), and [knowledge revision and deletion rules](KNOWLEDGE.md). The first milestone adds an owner-wide starting point. The research precedent for ranking by observed activity and relationships comes from [Mylyn's task-context study](https://eclipse.dev/mylyn/publications/2006-11-mylar-fse.pdf). The public-feed matching direction follows the [standing-query pattern](https://www.elastic.co/docs/reference/query-languages/query-dsl/query-dsl-percolate-query) and can use Brain's existing PostgreSQL store.
