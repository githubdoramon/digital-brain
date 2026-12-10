# Graph migration inventory

**9 December 2026 · graph worktree at base commit `64ee36eb` · local PostgreSQL 16 copy.** The active Brain migration ledger matches all 62 repository migrations through 0101 by version, filename and SHA-256. All 48 manifest tables in the inventory and the three legacy views exist in the `brain` schema. The inventory supports starting a converter on a disposable copy. The access differences and unresolved references below need explicit conversion outcomes before cutover. [Design and migration manifest](GRAPH.md)

## Coverage and integrity

| Measured on the copy | Result |
|---|---:|
| Tables and views in the Brain schema | 88 tables, 3 views |
| Manifest tables counted | 18 retiring, 30 retained |
| Other Brain tables | 40 |
| Brain tables without a matching table name in repository DDL or the two migration runners | 0 |
| Manifest table size including indexes and TOAST | 655.0 MiB |
| Retiring table size included in that total | 114.0 MiB |
| Foreign keys entering or leaving retiring tables | 30 |
| Unvalidated foreign keys or dangling non-null keys among those 30 | 0 |
| User triggers attached to retiring tables | 2 |
| Views depending directly on retiring tables | 1 |
| Brain database routine bodies naming a retiring table | 2 |
| JSON or array columns across Brain tables | 61 |

The repository sets the search path to `brain, public`. Six relation names occur in both schemas. All 51 manifest relations resolve in `brain` and none of their names are shadowed in `public`. Qualify the migration ledger and source relations explicitly when writing the converter. The public ledger has no recorded entries. Five Brain tables accounted for by the robot-gateway DDL and its migration runner explain why an orchestrator-only inventory appears short. A name match establishes inventory coverage only. Index definitions, trigger behavior and application compatibility still require rehearsal. The proposed `btree_gist` extension is available on the copy and has yet to be installed.

## Conversion outcomes that matter

| Domain | Counted behavior | Conversion consequence |
|---|---|---|
| Tasks and projects | 565 tasks. The catalog makes 539 installation-visible and 26 owner-scoped. Two derive their owner solely from the linked project. For 539 tasks the legacy assignee kind is user with no assignee reference or effective owner. Four task memberships and nine other record links reconcile to 13 members. Zero project/analysis-owner conflicts or mismatched private record links. | Preserve the 539 shared tasks. The subsequent [owner review](GRAPH_TYPED_IDENTITY.md#owner-reviewed-dispositions) assigns this exact cohort to the owner while preserving its prior visibility. The list and detail SQL scope the returned project, but select the underlying task without the catalog owner filter. My Day uses the catalog filter. Seed grants from the design’s catalog policy and exercise list, detail, My Day and mutations with two synthetic principals. This is a query-policy difference affecting 26 tasks, not a count of observed unauthorized reads. |
| Contacts and events | 589 contact relationships have 51 distinct oriented label pairs after trimming and lowercasing. Every row has a reciprocal label. Nineteen unordered contact pairs have multiple records. Eighteen oriented label pairs across 22 rows have a label outside the current lookup vocabulary. Of 1,454 events, 218 have a canonical venue and all 218 resolve. | Map by oriented role pair and keep distinct relationships between the same people. Review the dictionary locally or carry an explicit unclassified role. A vocabulary match alone proves neither orientation nor kinship. Translate the 218 populated venue fields to canonical venue assertions. |
| Knowledge identity | 11,784 facts, 16,425 subject links and 3,940 multi-subject facts. Every fact has its primary subject link. Beyond self/general, typed contacts, owner-scoped messaging identities and standalone entity references, 332 links span 19 owner-scoped subject references and 331 facts. Exact typed native lookups recover 299 project, 27 place, two event and two document links. The remaining two links have person-catalog records without an exact native contact match. | Resolve the additional 330 links to native nodes. Preserve the two person links with their scoped catalog identity and unresolved contact mapping. Preserve primary versus additional subjects and avoid inventing participant roles. |
| Knowledge history | 2,300 revision snapshots have a subject and an evidence array. 611 omit an explicit stored revision number. Current storage includes 1,490 historical-status, 2,121 uncertain-status, 13 conflicted-status, and one soft-deleted fact. Across facts, 11,362 lack both world-time bounds. Of 33 user facts, 30 are soft and already have an import reference. The other three are hard rules. The first inventory used the incorrect hard-mode spelling. The typed-map rehearsal caught the discrepancy and the corrected inventory uses the stored mode. | Preserve the snapshots and their recorded chronology. Distinguish an assigned migration version from an original revision number. Retain the original date precision and statuses. Reconcile soft imports once per owner and legacy ID. |
| Evidence and receipts | 213,744 source snapshots across 71,888 distinct owner/kind/entity keys. 329 keys have multiple snapshots. Among five checked native source kinds, 13 snapshots outlive their native record. Ninety-one snapshots lack a payload sent time. Across the enumerated evidence arrays, all 26,035 entries reference an existing source and include a nonempty quote, with zero private-owner mismatches. Five arrays are empty. All 101 non-array collections are contact-change resolution receipts. Their contact maps contain 83 entries and all resolve. | Preserve archival source revisions and known times. Grouping by native key does not establish independence between forwarded or derived records. Decode the resolution objects as workflow outcomes alongside their separate supporting evidence. Quote presence does not verify its location in the original passage. |
| Messaging, proposals and photos | 69,090 messages, 69,379 revisions, 837 observed memberships, and 167 current contact links. One historical relink destination no longer resolves. Of 6,190 non-null reply references, 59 have no target and seven have multiple targets under account + conversation + provider message key. One of 186 proposed-event contact-array entries no longer resolves. There are 127 event attachments and 164 pictured-contact links. No asset in this copy spans two events. | Preserve historical relinks, ambiguous replies and stale proposal targets with their original scope and resolution state. Keep proposal acceptance checks. Use synthetic cases to exercise two events sharing an asset and a task belonging to two projects. The sample contains neither configuration. |
| Operational and embedded references | Four chat threads carry nonempty workspace state. The copy contains 363 intelligence proposals, 135 event proposals, 132 event-proposal media records and 26 dated task evidence records. | Include the workspace decoder, proposal lifecycle, accepted targets, dismissals and task actions in the conversion manifest. Keep signed/raw source payloads intact. Four nonempty workspaces is a population count, not a validation of their internal references. |

**Task ownership and status.** Shared means that both the linked project's owner and the task's analysis owner are absent. An empty assignee field alone does not determine visibility. The inventory includes all task statuses, using the existing completed spellings (`completed`, `complete`, `done`, `accomplished`, `closed`) after trimming and lowercasing.

| Catalog visibility | Completed | Cancelled | Other statuses | Total |
|---|---:|---:|---:|---:|
| Shared | 536 | 0 | 3 | 539 |
| Owner-scoped | 20 | 0 | 6 | 26 |
| Total | 556 | 0 | 9 | 565 |

**Contact roles.** The first reviewed [alias dictionary](../../graph_cutover/contact_role_aliases.json) covers spelling variants of coworker and familiar forms of mother, father and grandparents. Applying it on each side changes at least one normalized label on 448 of 589 rows. The number of distinct oriented label pairs falls from 51 to 50. Two groups with the same ordered contact endpoints would now share a canonical pair despite having different legacy labels. Keep their rows and evidence until episode reconciliation. The original source labels stayed inside PostgreSQL.

The full counts include each table and view, each checked evidence shape, source kind and unresolved-reference category. Status and missing-field measures may overlap. [Aggregate counts](../../../../outputs/graph-migration-inventory/counts.json)

## Application surface and next implementation step

A literal-name scan at the base commit found **40 production Python modules** under the orchestrator mentioning at least one of the 18 retiring tables or three legacy views. It excludes tests and scripts. Field-only consumers, dynamic SQL, client payloads, and external clients can add dependencies. The highest-value entry points for the first parity fixtures are:

| Baseline behavior | Repository entry points |
|---|---|
| Membership visibility, task detail, task mutation and My Day | [Project links](../../projects.py), [task service](../../todos.py), [task routes](../../routes/todos.py), [My Day](../../routes/my_day.py) |
| Role orientation, enriched contacts and merge | [Contact relationships](../../contacts.py), [contact-change receipts](../../contact_learning.py), [enrichment proposals](../../contact_enrichment_proposals.py) |
| Venue, attachments and pictured contacts | [Events](../../events.py), [attachment and tag operations](../../event_photos.py), [event proposals](../../proposed_events.py) |
| Historical and multi-subject knowledge, source retrieval | [Knowledge](../../knowledge.py), [opaque ID handling](../../knowledge_references.py), [retrieval](../../intelligence_graph.py), [packet construction](../../intelligence_context.py) |
| Identity resolution, reply and participation basis | [Messaging archive](../../messaging_archive.py), [archive schema](../../db_migrations/0073_messaging_archive.sql) |

**The typed identity converter now runs against the local copy.** See the [mapping contracts, dispositions and rehearsal results](GRAPH_TYPED_IDENTITY.md). The original inventory specified the following acceptance checks. Record one disposition for each legacy key and reference: exact native node, preserved scoped archival identity, unresolved reference, or documented ambiguity. The baseline above gives concrete expected counts for that stage. Build synthetic access-parity fixtures alongside it. Subsequent gates include actual per-owner reconciliation inside the database, client and job payload coverage, runtime grants, the full release-code migration, performance under load and restore/reopen rehearsal. No migration DDL or production rollout was exercised here.

## Reproducing the snapshot

The [inventory script](../../scripts/graph_migration_inventory.py) connects to the local Docker socket and the `memdb` container using its configured login inside the container. Every inventory query runs in the same repeatable-read, read-only transaction. PostgreSQL performs comparisons and joins locally. The script emits a fixed vocabulary of checks with integer results and suppresses raw database error details. Run it from the graph worktree:

```sh
python3 backend/orchestrator/scripts/graph_migration_inventory.py
```

The saved results came from one completed invocation. No row samples, relationship labels, record keys, account identifiers, source passages or model calls were used in reporting.
