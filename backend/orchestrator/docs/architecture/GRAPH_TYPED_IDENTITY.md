# Graph cutover typed identity map

The identity rehearsal gives the converter a stable destination for each enumerated legacy key and a disposition for each decoded reference occurrence. A destination can name a future node, episode, version, participant, workflow record or retained native key. The subsequent cutover writer uses that distinction when materializing graph records. An audit handle for a worker row confers no graph identity or read permission in the application. [Graph migration manifest](GRAPH.md#migration-manifest)

## What is stored on the copy

Only the local PostgreSQL schema `graph_identity_rehearsal` contains the row-level ledgers. It is outside the application search path. The procedure revokes public schema access, serializes concurrent rehearsals, checks the repository migration ledger, and reads one repeatable snapshot per run. It writes the following four tables in one transaction. A failure rolls back the map replacement. The reviewed decisions described below supply the effective cutover outcome.

| Table | Local lookup contract |
|---|---|
| `targets` | Stable rehearsal bigint for an exact structured address containing destination kind, owner namespace, provider instance and key. Component boundaries survive punctuation in IDs. A native row key also includes its legacy table. The registry retains allocated handles for repeat runs. |
| `legacy_map` | One row per source table and complete legacy PK tuple, with owner, instance, conversion policy and target handle. Source tables here have installation-unique PK tuples. Private and provider lookups still check the target namespace. Multiple legacy rows may intentionally resolve to one handle. |
| `reference_map` | One row per originating record, field or constraint, and array ordinal, dictionary key or scalar position. Records the requested target family, original lookup tuple, disposition, number of eligible candidates and the chosen handle when unique. Repeated entries in a citation array retain separate positions. |
| `ambiguous_candidates` | Every eligible handle for each ambiguous occurrence. The occurrence has no chosen target. The converter can preserve the original uncertainty even if a later archive import changes the provider lookup. |

The retained application tables supply original source text, evidence arrays, historical snapshots, payloads, occurrence times and existing workflow state. A ledger entry points back to its exact occurrence. It does not duplicate those payloads. Scope on a staging handle describes the lookup namespace. Current grants, source eligibility, history and domain write permission remain separate checks at cutover.

## How legacy references translate

| Legacy origin | Conversion contract |
|---|---|
| Native keys and relationship rows | Enumerate complete PKs in constraint order for all 48 manifest tables. Give different proposal families, source revisions, chat and messenger messages different types. Preserve each reciprocal contact row, record membership, attachment and pictured-contact record by its own key. Episode keys preserve identity while predicate selection and version materialization happen later. |
| Relational references | Enumerate every PostgreSQL FK with either end in the manifest, including incoming operational references. Match every populated component to the declared parent columns, then use that parent's mapped PK. This handles alternate unique keys, native ownership, project membership, current venue and a pictured-contact tag targeting a particular event attachment. Independently count the populated tuples for each constraint. Retained workflow and worker FKs continue to address their native records. |
| Task ownership, assignee and action | Take the project's owner first and otherwise the analysis owner. A legacy user assignment with an omitted ref or the explicit `self` sentinel resolves only when an effective owner exists. Preserve the unresolved user or unknown state otherwise. Contact and messaging identity assignments require exact kind and an eligible owner namespace. Dated actions lack a PK. Address their multiset by task, owner, action, original timestamp, evidence digest and duplicate ordinal. Physical row locators are transaction-local. |
| Learned subjects and imports | Resolve the complete prefixed ref against eligible native contacts, messaging identities, projects, events, places or documents. Resolve `self` to the owner's principal and `general` to that owner's general subject. A standalone `entity:` catalog entry gets a scoped concept. Preserve other catalog-only refs as scoped archival identities. Map current primary, additional, summary and historical subject occurrences individually. An already imported soft fact aliases the existing claim only under the exact owner and legacy fact ID. A remaining soft fact gets one claim address. A hard rule stays in its controlled native workflow. |
| Sources and citations | Give each snapshot a revision identity and each exact owner/kind/entity tuple an original-root address. Resolve the native backing separately so its absence preserves the snapshot. Resolve each enumerated citation's source ID under the citing owner or an installation-visible source. Check embedded entity IDs against the exact cited revision, kind and root. Keep original passages, parts and all known times on the legacy payload. Distinct snapshots of the same root do not establish independent corroboration. |
| Messaging and event media | Scope provider aliases by owner, provider and account. A sender-qualified provider message key can identify a message uniquely. A reply carries fewer fields and uses only its recorded account, conversation and external reply ID. Preserve every match when that is ambiguous. Identity relink history keeps old and new contact references separately. Map Immich assets in the installation's configured provider instance. Each event attachment has its own identity even when another event uses that asset. |
| Proposals and saved work | Resolve accepted IDs by proposal family and kind. Preserve deduplication tokens, expected versions, review keys and source cursors with their existing workflow meaning. Decode typed finding fields, additional subjects, contact-plan choices, historical contacts, receipt maps, evidence arrays and suggested contacts by position. Event update drafts retain saved event/place refs. Selected and ranked draft places use the proposal-local Google candidate list. A saved candidate or receipt creates no accepted relationship. |
| Chat workspaces, news and delivery | A goal, note or reference message pin must belong to the same Brain thread and owner. An entity pin uses its declared kind. Map delivered items and interactions to the recorded briefing, item and story. Feed keywords and provider metadata retain their domain meanings. Raw prose, signed payloads and URLs stay intact. |

An **exact** occurrence has one eligible destination. **Archival** selects one scoped catalog identity with an unresolved native interpretation. **Missing** preserves the original reference or absent assignee state with no eligible destination. **Ambiguous** retains multiple candidates. **Retained** preserves a native token, proposal-local label or workflow state that requires no graph target. **Deferred** flags an unsupported evidence collection shape for local review. A receipt can contain fields produced by earlier workflow versions. An unresolved historical target is insufficient authority to create a current record or apply a proposal.

## Verification and coverage

The runner compares per-table row counts with the native relations, reconciles keys by table, owner and instance, checks FK occurrence totals, verifies provider self-aliases, rejects private-target mismatches in decoded lookups, and checks candidate counts against the ambiguity ledger. Twelve synthetic cases exercise the same resolver for opaque IDs, private principals, archival subjects, ambiguous replies and shared/private roots. Their writes roll back within the rehearsal transaction.

Run from the graph worktree with the local `memdb` container available:

```sh
python3 -B backend/orchestrator/scripts/graph_identity_map.py
python3 -B backend/orchestrator/scripts/graph_identity_map.py --verify-repeat
```

The second command requires exact set equality in both directions for every key, reference occurrence and ambiguity candidate, including target IDs. The source copy must be stable for this comparison. The only output is a fixed list of integer aggregates. PostgreSQL error details and source values stay local. [Rehearsal SQL](../../graph_cutover/typed_identity.sql) · [Synthetic cases](../../graph_cutover/typed_identity_checks.sql) · [Runner](../../scripts/graph_identity_map.py)

The executed tables and typed JSON paths above define the coverage of this stage. Other operational tables retain their native identities. A payload field outside a declared decoder is preserved in the original record and has no inferred graph target. Out-of-repository client payloads, opaque job envelopes beyond the enumerated paths, release-code rewrites, historical episode reconstruction, grants and reader parity remain separate cutover checks. The rehearsal installs no application migration and performs no model calls.

## Local rehearsal on 9 December 2026

| Aggregate | Result |
|---|---:|
| Manifest / additional native tables | 48 / 19 |
| Legacy keys / distinct destinations used by those keys | 886,025 / 885,755 |
| Reference occurrences / populated FK occurrences included | 1,480,501 / 733,327 |
| Exact / scoped archival / retained | 1,479,099 / 5 / 677 |
| Missing / ambiguous / deferred decoded occurrences | 713 / 7 / 0 |
| Candidate handles across the seven ambiguous replies | 14 |
| Source revisions / distinct owner-scoped roots | 213,744 / 71,888 |
| Enumerated legacy evidence entries / unresolved citation targets | 26,035 / 0 |
| Knowledge-subject links / catalog-only person links | 16,425 / 2 |
| Imported soft facts / remaining soft facts / retained hard rules | 30 / 0 / 3 |
| Per-owner reconciliation differences | 0 |

The 713 missing occurrences comprise **539 task assignees**, **70 intelligence-proposal references**, **59 message replies**, **23 news-interaction references**, **19 source references**, **one historical knowledge reference**, **one identity relink destination** and **one proposed-event contact**. Thirteen of the 19 source occurrences refer to absent native backing records. Their revision and root identities survive. The five archival occurrences include the two catalog-only person links counted specifically in the subject-link table. [Full aggregate report](../../../../outputs/graph-migration-inventory/identity-counts.json)

The 539 shared tasks remain distinguishable from the two owner-scoped tasks whose assignee ref explicitly said `self`. Correcting the original inventory's hard-rule spelling reconciled all 33 user facts. Two full runs passed all twelve synthetic cases. The second returned identical aggregates and verified exact equality of every mapped key, reference occurrence and ambiguity candidate against the first run.

## Owner-reviewed dispositions

The source totals above describe what was recorded before review. Consume `graph_identity_rehearsal.cutover_reference_map` when writing the destination. It includes both the source outcome and the effective cutover target and outcome. [Decision tables and projection](../../graph_cutover/reviewed_identity_decisions.sql)

- **539 assignments.** The owner identified these as personal tasks. The frozen input records each task ID, original creation time and designated principal. A match also requires a still-shared task with the original empty user assignment. Produce one private assignment to the designated principal, keeping task visibility and completion status. Record owner adjudication as the basis. The original creation time identifies the task and supplies no evidence of when the assignment began.
- **115 missing references across the six other families.** Omit the unavailable link at cutover. Keep the surviving source, revision, receipt or draft where its retention policy permits. Never invent an endpoint. A proposal that needs the omitted target requires renewed validation before acceptance. The decision matches the individual occurrence, original lookup tuple and source owner. A newly resolvable occurrence takes its actual target.
- **59 missing and seven ambiguous reply references.** Preserve their reply keys and candidate evidence. Resolve again after message identity reconciliation. A reply can settle a wait even if it created no new task or fact.

The private decision inputs are held on the reviewed copy. Carry them through the offline release rehearsal alongside the source copy. A fresh copy with empty inputs defaults to the raw outcomes. Compare the approved counts and the eligible key set before release. Never apply the cohort rule to new tasks or grant a shared audience access to private principal information.

**WhatsApp split edits.** On the local copy, five of seven ambiguous reply occurrences matched one original row and one edit row. Across the archive, the diagnostic found 51 candidate original/edit pairs, including messages with no reply. Twenty-two have a verified account-scoped author mapping. Twenty-nine disagree on the outgoing flag. In the reviewed example the sender appeared once under a phone address and once under a linked identifier, with different direction flags and no verified alias. Preserve the observed mutation and both archived revisions. Message-level adjudication or stronger provider metadata is needed before unifying those roots. None of these counts establishes 51 independent user confirmations.

The reviewed effective dispositions survived an exact repeat comparison. Rollback-only checks showed that a changed task creation time or a changed missing target invalidates the corresponding decision. The live task writers and the WhatsApp connector transition with the graph release.
