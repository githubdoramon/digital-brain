"""Rehearse the graph identity conversion on the local memdb copy. Emit counts only."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

from graph_migration_inventory import KEPT, RETIRED, ROOT, lit

SQL = ROOT / "backend/orchestrator/graph_cutover/typed_identity.sql"

# A row address names the intended record, episode, or workflow entry. It grants no access.
KINDS = {
    "contacts": "contact",
    "contact_groups": "contact_group",
    "places": "place",
    "events": "event",
    "documents": "document",
    "todos": "task",
    "intelligence_projects": "project",
    "intelligence_knowledge": "claim",
    "intelligence_knowledge_revisions": "claim_revision",
    "knowledge_entities": "catalog",
    "knowledge_subjects": "claim_participant",
    "knowledge_summaries": "summary",
    "intelligence_sources": "source_revision",
    "user_facts": "rule_or_soft_fact",
    "intelligence_task_evidence": "task_action",
    "messaging_accounts": "provider_account",
    "messaging_conversations": "conversation",
    "messaging_messages": "message",
    "messaging_revisions": "message_revision",
    "messaging_identities": "identity",
    "conversation_threads": "thread",
    "conversation_messages": "chat_message",
    "news_topics": "feed",
    "news_story_clusters": "story",
    "news_story_mentions": "publisher_item",
    "daily_briefings": "briefing",
    "daily_briefing_news_items": "delivered_item",
    "intelligence_proposals": "intelligence_proposal",
    "proposed_events": "event_proposal",
    "contact_enrichment_proposals": "contact_proposal",
    "event_photos": "attachment",
}
EPISODES = set(RETIRED) - KINDS.keys()
METRICS = {
    "manifest_tables": "SELECT count(*) FROM profiles WHERE manifest",
    "additional_native_tables": "SELECT count(*) FROM profiles WHERE NOT manifest",
    "hard_rules": "SELECT count(*) FROM legacy_map WHERE relation='user_facts' AND policy='retained_native'",
    "unimported_soft_facts": "SELECT count(*) FROM legacy_map WHERE policy='soft_claim'",
    "ambiguity_candidates": "SELECT count(*) FROM ambiguous_candidates",
    "unresolved_citation_roots": "SELECT count(*) FROM reference_map WHERE requested_kind='citation_root' AND outcome<>'exact'",
    "unresolved_citations": "SELECT count(*) FROM reference_map WHERE requested_kind='source_revision' AND outcome<>'exact'",
    "missing_proposal_snapshot_refs": "SELECT count(*) FROM reference_map WHERE outcome='missing' AND relation='intelligence_proposals'",
    "missing_knowledge_history_refs": "SELECT count(*) FROM reference_map WHERE outcome='missing' AND relation='intelligence_knowledge_revisions'",
    "legacy_keys": "SELECT count(*) FROM legacy_map",
    "distinct_destinations": "SELECT count(DISTINCT target_id) FROM legacy_map",
    "references": "SELECT count(*) FROM reference_map",
    "fk_occurrences": "SELECT count(*) FROM reference_map WHERE path LIKE 'fk.%'",
    "source_revisions": "SELECT count(*) FROM legacy_map WHERE relation='intelligence_sources'",
    "source_roots": "SELECT count(DISTINCT target_id) FROM reference_map WHERE path='original_root'",
    "citations": "SELECT count(*) FROM reference_map WHERE path LIKE '%.source_id' AND path NOT LIKE 'payload.%'",
    "imported_soft_facts": "SELECT count(*) FROM legacy_map WHERE policy='import_alias'",
    "subject_links": "SELECT count(*) FROM reference_map WHERE relation='knowledge_subjects' AND path='subject_ref'",
    "archival_subject_links": "SELECT count(*) FROM reference_map WHERE relation='knowledge_subjects' AND path='subject_ref' AND outcome='archival'",
    "archival_source_snapshots": "SELECT count(*) FROM reference_map WHERE path='native_backing' AND outcome='missing'",
    "missing_replies": "SELECT count(*) FROM reference_map WHERE path='reply_id' AND outcome='missing'",
    "ambiguous_replies": "SELECT count(*) FROM reference_map WHERE path='reply_id' AND outcome='ambiguous'",
    "unassigned_legacy_users": "SELECT count(*) FROM reference_map WHERE path='assignee' AND outcome='missing' AND requested_kind='principal'",
    "missing_proposed_contacts": "SELECT count(*) FROM reference_map WHERE path='suggested_contact_ids' AND outcome='missing'",
    "missing_historical_contacts": "SELECT count(*) FROM reference_map WHERE path IN ('old_contact_id','new_contact_id') AND outcome='missing'",
    "whatsapp_split_edit_direction_conflicts": "SELECT count(*) FROM whatsapp_edit_candidates WHERE NOT direction_agrees",
    "whatsapp_split_edit_pairs": "SELECT count(*) FROM whatsapp_edit_candidates",
    "whatsapp_split_edit_verified_authors": "SELECT count(*) FROM whatsapp_edit_candidates WHERE verified_author_pair",
    "reviewed_shared_task_assignments": "SELECT count(*) FROM cutover_reference_map WHERE cutover_outcome='assigned_by_owner'",
    "reviewed_missing_links_omitted": "SELECT count(*) FROM cutover_reference_map WHERE cutover_outcome='omit_missing_link'",
    "remaining_missing_after_review": "SELECT count(*) FROM cutover_reference_map WHERE cutover_outcome='missing'",
    "per_owner_row_mismatches": "SELECT count(*) FROM owner_differences",
}
for relation in RETIRED + KEPT:
    METRICS["missing_in_" + relation] = (
        f"SELECT count(*) FROM reference_map WHERE outcome='missing' AND relation={lit(relation)}"
    )
for outcome in ("exact", "archival", "missing", "ambiguous", "retained", "deferred"):
    METRICS["references_" + outcome] = (
        f"SELECT count(*) FROM reference_map WHERE outcome='{outcome}'"
    )


def build(verify_repeat=False):
    profiles = [
        (t, KINDS.get(t, "relationship_episode" if t in EPISODES else "native_record"))
        for t in RETIRED + KEPT
    ]
    migrations = sorted(
        (ROOT / "backend/orchestrator/db_migrations").glob("[0-9][0-9][0-9][0-9]_*.sql")
    )
    migrations = [migration for migration in migrations if migration.name[:4] <= "0101"]
    if not migrations:
        raise ValueError("Missing local migration ledger")
    ledger = [(m.name[:4], m.name, hashlib.sha256(m.read_bytes()).hexdigest()) for m in migrations]

    def values(rows):
        return ",".join("(" + ",".join(map(lit, row)) + ")" for row in rows)

    metrics = "\n".join(f"SELECT '{label}',({query});" for label, query in METRICS.items())
    snapshot = """CREATE TEMP TABLE previous_keys AS TABLE graph_identity_rehearsal.legacy_map;
    CREATE TEMP TABLE previous_refs AS TABLE graph_identity_rehearsal.reference_map;
    CREATE TEMP TABLE previous_candidates AS TABLE graph_identity_rehearsal.ambiguous_candidates;
    CREATE TEMP TABLE previous_decisions AS SELECT relation,row_key,path,occurrence,cutover_outcome,cutover_target_id
      FROM graph_identity_rehearsal.cutover_reference_map WHERE cutover_outcome<>outcome;"""
    repeat_check = """DO $repeat$ BEGIN
    IF EXISTS (TABLE previous_keys EXCEPT TABLE graph_identity_rehearsal.legacy_map)
    OR EXISTS (TABLE graph_identity_rehearsal.legacy_map EXCEPT TABLE previous_keys)
    OR EXISTS (TABLE previous_refs EXCEPT TABLE graph_identity_rehearsal.reference_map)
    OR EXISTS (TABLE graph_identity_rehearsal.reference_map EXCEPT TABLE previous_refs)
    OR EXISTS (TABLE previous_candidates EXCEPT TABLE graph_identity_rehearsal.ambiguous_candidates)
    OR EXISTS (TABLE graph_identity_rehearsal.ambiguous_candidates EXCEPT TABLE previous_candidates)
    OR EXISTS (TABLE previous_decisions EXCEPT SELECT relation,row_key,path,occurrence,cutover_outcome,cutover_target_id
        FROM graph_identity_rehearsal.cutover_reference_map WHERE cutover_outcome<>outcome)
    OR EXISTS (SELECT relation,row_key,path,occurrence,cutover_outcome,cutover_target_id
        FROM graph_identity_rehearsal.cutover_reference_map WHERE cutover_outcome<>outcome EXCEPT TABLE previous_decisions)
    THEN RAISE EXCEPTION 'Repeat differs'; END IF; END $repeat$;"""
    return (
        SQL.read_text()
        .replace(
            "-- @synthetic_checks",
            SQL.with_name("typed_identity_checks.sql").read_text(),
        )
        .replace(
            "-- @review_decisions", SQL.with_name("reviewed_identity_decisions.sql").read_text()
        )
        .replace("-- @snapshot", snapshot if verify_repeat else "")
        .replace("-- @repeat_check", repeat_check if verify_repeat else "")
        .replace(
            "-- @profiles",
            "INSERT INTO profiles(relation,kind) VALUES " + values(profiles) + ";",
        )
        .replace("-- @ledger", "INSERT INTO expected_ledger VALUES " + values(ledger) + ";")
        .replace("-- @counts", metrics)
    )


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-repeat",
        action="store_true",
        help="Require exact equality to the previous rehearsal",
    )
    args = parser.parse_args()
    socket = Path.home() / ".docker/run/docker.sock"
    if not socket.is_socket():
        socket = Path("/var/run/docker.sock")
    command = [
        "docker",
        "--host",
        "unix://" + str(socket),
        "exec",
        "-i",
        "memdb",
        "sh",
        "-c",
        'exec psql -X -qAt -f - -v VERBOSITY=sqlstate -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}"',
    ]
    result = subprocess.run(
        command, input=build(args.verify_repeat), text=True, capture_output=True, check=False
    )
    if result.returncode:
        # Never forward a PostgreSQL DETAIL, query, identifier or row value.
        codes = re.findall(r"ERROR:\s+([0-9A-Z]{5})\b", result.stderr)
        stages = re.findall(r"^stage ([a-z_]+)$", result.stdout, re.M)
        lines = re.findall(r"psql:<stdin>:([0-9]+):", result.stderr)
        raise SystemExit(
            f"Identity rehearsal failed at {stages[-1] if stages else 'connection'} "
            f"(SQLSTATE {codes[-1] if codes else 'unavailable'}, script line {lines[-1] if lines else 'unknown'})"
        )
    counts = {}
    for line in result.stdout.splitlines():
        if re.fullmatch(r"stage [a-z_]+", line):
            continue
        key, _, value = line.partition("|")
        if key not in METRICS or key in counts or not re.fullmatch(r"[0-9]+", value):
            raise SystemExit("Unexpected rehearsal output suppressed")
        counts[key] = int(value)
    if counts.keys() != METRICS.keys():
        raise SystemExit("Incomplete aggregate report")
    print(json.dumps(counts, indent=2, sort_keys=True))


if __name__ == "__main__":
    run()
