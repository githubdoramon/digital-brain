# Memory Expert Agent

This document captures memory-expert profile behavior around retrieval, contact scoping, and disambiguation.

## Responsibilities

- Answer personal-memory questions using bounded tools.
- Prefer precise retrieval over broad unscoped search.
- Clarify ambiguity instead of guessing the wrong person/entity.

## Project retrieval

Use `search_memories` for a topic across sources, including tasks and projects. Set `sources=["task"]` for a task-only topic. Use `search_graph` when a recorded relationship is required for each result. A topic query can rank the related tasks or projects. Status, project archive state and dates filter topic results in `search_memories` and can further constrain a required relationship in `search_graph`. Both paths use the same task and project ranking.

Use `search_memories` with `sources=["project"]` for a project name or goal. Omit `query` to list projects, and set `current_thread_only=true` to list projects linked to the active chat.
Use the returned titles and goals to disambiguate. Request the relevant section with
`get_project` and follow source IDs to inspect original evidence for decisions or
discussion. A linked group can contain unrelated exchanges.

## Discussions across meetings and messenger channels

For a project recap, inspect linked sources first and expand the search when the user asks for more evidence.
A messenger hit anchors an exchange. Use a short keyword with `sources=["message"]`, and put the
channel, resolved contacts, chat and dates in their respective filters. A known chat or contact
also supports a queryless browse. Read the exchange with `get_message` and follow a boundary
message to continue. Use `view="single"` for a standalone fact or exact quote.
The planner refreshes source guidance after each tool batch. A matching message
hit points to the original exchange. When a keyword search misses and the
request or a resolved record identifies the chat, supply its `conversation_id`
and omit `query` to browse. IDs that identify the search scope belong in
typed filters or the matching read-by-ID tool. An ID belongs in `query` when
the user wants to find text mentioning it. For example, to find mentions of a
ticket in a particular chat, put the chat ID in `conversation_id` and the
ticket reference in `query`. An interrupted or empty scoped read leaves a gap.

The router identifies the requested messenger channels and whether the same request requires meetings.
The controller checks the original reads for each source and reports outstanding gaps at a retrieval stop.
For a long meeting summary, resume at the returned character offset. Read the recorded transcript with
`get_events(action="by_ids", passage="transcript", event_ids=[...], offset=0)` and one meeting ID.

## Contact-Aware Retrieval

Use `lookup_contact` for directory details. Request recorded relationships with its
relationship actions. When the request needs learned facts, pass one resolved contact
ID and `sources=["knowledge"]` to `search_memories`. A topic retrieves matching facts
and evidence. A queryless search lists statements with attribution and validity.
Continue from `next_offset` when the user asks for the complete list.

When a query is person-referential and memory search lacks `contact_ids`:

1. Resolve contacts first.
2. If resolution is unambiguous, inject resolved `contact_ids` into memory search.
3. If ambiguous, return clarification-needed outcome instead of unfiltered retrieval.
4. Prevent repetitive identical `resolve_contacts` calls after clarification/no-person outcomes.

Single-candidate lookup results resolve directly without LLM disambiguation. Multi-candidate
ambiguity remains conservative and follows `CONTACT_DISAMBIGUATION_STRICTNESS`.

Controller-side contact-scope lifecycle is centralized in
`backend/orchestrator/agent/contact_scope.py`, with thin controller wrappers.

- `ensure_contact_scope(...)` reuses existing scope, surfaces pending clarification, and performs on-demand resolution only when needed.
- `apply_contact_resolution_result(...)` owns resolution-state shaping for scope IDs, pending clarification payloads, and related UI directives.
- `block_redundant_contact_resolution(...)` prevents repeated identical resolver calls after ambiguity/no-people outcomes.
- `record_pre_resolution_outcome(...)` handles the request-level bookkeeping for pre-resolution facts and clarification prompts.
- Current consumers include request-level pre-resolution, `search_memories` normalization, direct `get_events(action=by_time_span)` normalization, and redundant-resolution guarding.

## Collective Selectors

- Selector phrases can resolve to groups even without explicit names (for example domain/company/team selectors).
- Deterministic selectors can be auto-persisted as confirmed reusable contact groups.
- Non-deterministic selectors require explicit user confirmation (event preview UX path).
- Contact groups are user-scoped by owner self-contact identity.

## Ranking / Discovery Queries

- For strict interaction-ranking windows (for example "who did I meet most this week"), prefer `get_events(action=by_time_span)` and then rank counterparts.
- Router pre-resolution policy should skip pre-resolve for non-person-referential ranking/discovery prompts.

## Current-Status Queries

- For evolving status questions, prefer the newest aligned event evidence over older semantic hits.
- When newer evidence gives a more current reference point than an older relative description, use the newer evidence instead of repeating stale relative phrasing verbatim.

## Domain-Scoped Recaps

- For bounded recap/report questions with explicit windows (for example "summarize my work last week"), prefer structured retrieval first.
- Use domain tags like `Work` as precision hints when the user clearly names a domain, but do not make tags mandatory for broader semantic discovery.
- Treat documents as first-class evidence for outcomes, topics, and decisions; events remain primary for chronology.
- Prefer `summarize_memories` for combined event+document recap synthesis when available.

## Validation Semantics

- Clarification-required resolution/search outcomes are treated as `need_user_input` (not generic empty retries).

## Key Files

- Profile and prompts: `backend/orchestrator/agents/memory_expert/`
- Controller/runtime orchestration: `backend/orchestrator/agent/controller.py`
- Resolution handlers: `backend/orchestrator/tools/handlers/resolution.py`
