"""Build the private graph foundation on the local memdb copy. Emit integer aggregates only."""

import argparse
import json
import re
import subprocess
from pathlib import Path

from graph_identity_map import KINDS
from graph_migration_inventory import KEPT, RETIRED, ROOT, lit

SQL = ROOT / "backend/orchestrator/graph_cutover"
METRICS = {
    "nodes": "SELECT count(*) FROM graph_nodes",
    "assertions": "SELECT count(*) FROM graph_assertions",
    "binary_assertions": "SELECT count(*) FROM graph_assertions WHERE shape='binary'",
    "claims": "SELECT count(*) FROM graph_assertions WHERE shape='claim'",
    "versions": "SELECT count(*) FROM graph_assertion_versions",
    "archived_claim_versions": "SELECT count(*) FROM graph_assertion_versions WHERE archived_snapshot",
    "claim_citations": "SELECT count(*) FROM graph_citations",
    "workflow_citations": "SELECT count(*) FROM graph_record_citations",
    "pinned_legacy_versions": "SELECT count(*) FROM graph_legacy_version_pins",
    "reconciled_contact_relationships": "SELECT count(*) FROM binary_rows b JOIN km k ON k.target_id=b.id WHERE k.relation='contact_relationships'",
    "classified_contact_relationships": "SELECT count(*) FROM binary_rows b JOIN km k ON k.target_id=b.id WHERE k.relation='contact_relationships' AND b.predicate<>'CONTACT_RELATION'",
    "split_message_candidates_withheld": "SELECT count(*) FROM graph_identity_rehearsal.whatsapp_edit_candidates",
    "claim_participants": "SELECT count(*) FROM graph_participants",
    "structural_steps": "SELECT count(*) FROM graph_structure",
    "reviewed_assignments_visible_to_owner": "SELECT sum(visible_count) FROM assignment_visibility",
    "reviewed_assignments_visible_to_other_owners": "SELECT sum(wrong_audience) FROM assignment_visibility",
    "assigned_tasks": "SELECT count(*) FROM binary_rows WHERE predicate='ASSIGNED_TO'",
    "reviewed_self_assignments": "SELECT count(*) FROM binary_rows WHERE qualifiers->>'origin'='owner_review'",
    "omitted_references": "SELECT count(*) FROM refs WHERE outcome='omit_missing_link'",
    "unresolved_replies": "SELECT count(*) FROM refs WHERE path='reply_id' AND outcome='missing'",
    "ambiguous_replies": "SELECT count(*) FROM refs WHERE path='reply_id' AND outcome='ambiguous'",
    "reply_edges": "SELECT count(*) FROM graph_structure WHERE predicate='REPLY_TO'",
    "project_memberships": "SELECT count(*) FROM binary_rows WHERE predicate='IN_PROJECT'",
    "canonical_venues": "SELECT count(*) FROM binary_rows WHERE predicate='AT_PLACE'",
}

for provider in ("whatsapp", "telegram", "teams"):
    for metric in ("messages", "colliding_keys", "possible_split_keys"):
        METRICS[f"{provider}_{metric}"] = (
            f"SELECT {metric} FROM messenger_coverage WHERE provider={lit(provider)}"
        )


# Only these derived relations are replaced, transactionally. Scope and generated
# identifier registries and the original observation baseline survive every run.
TABLES = (
    "graph_version_inputs",
    "graph_node_origins",
    "graph_legacy_version_pins",
    "graph_record_citations",
    "graph_required_inputs",
    "graph_structure",
    "graph_citations",
    "graph_participants",
    "graph_assertion_versions",
    "graph_assertions",
    "graph_value_types",
    "graph_endpoint_types",
    "graph_predicates",
    "graph_read_grants",
    "graph_nodes",
    "graph_node_kinds",
)


def contact_role_schema():
    aliases = json.loads((SQL / "contact_role_aliases.json").read_text())
    values = ",".join(f"({lit(a)},{lit(b)})" for a, b in sorted(aliases.items()))
    return (
        (SQL / "graph_contact_roles.sql")
        .read_text()
        .replace(
            "-- @aliases",
            "INSERT INTO graph_contact_aliases VALUES "
            + values
            + " ON CONFLICT(alias) DO UPDATE SET canonical=EXCLUDED.canonical;",
        )
    )


def build(verify_repeat=False, *, empty_install=False):
    source = "\n".join(
        (contact_role_schema() if name == "graph_contact_roles.sql" else (SQL / name).read_text())
        for name in (
            "graph_schema.sql",
            "graph_contact_roles.sql",
            "graph_convert.sql",
            "graph_provenance.sql",
            "graph_integrity.sql",
            "graph_edges.sql",
            "graph_checks.sql",
            "graph_fixture.sql",
            "graph_messenger_checks.sql",
        )
    )
    source = source.replace("-- @manifest", ",".join(map(lit, KEPT + RETIRED)))
    kinds = set(KINDS.values()) | {
        "asset",
        "principal",
        "general",
        "hard_rule",
        "concept",
        "archival_subject",
        "source_root",
        "assertion",
        "draft_place",
        "archival_transition",
    }
    source = source.replace(
        "-- @node_kinds",
        "INSERT INTO graph_node_kinds VALUES "
        + ",".join("(" + lit(k) + ")" for k in sorted(kinds))
        + ";",
    )
    metrics = "\n".join(f"SELECT '{label}',({query});" for label, query in METRICS.items())
    reset = (
        "DROP VIEW IF EXISTS graph_edges,graph_readable_binary,graph_binary_heads,graph_direct_inputs,graph_group_denials;\nDROP TABLE IF EXISTS "
        + ",".join(TABLES)
        + ";\n"
    )
    before, after = "", ""
    if verify_repeat:
        before = "\n".join(
            f"CREATE TEMP TABLE previous_{t} ON COMMIT DROP AS TABLE {t};" for t in TABLES
        )
        after = "\n".join(
            f"""DO $$ BEGIN IF EXISTS (TABLE previous_{t} EXCEPT ALL TABLE {t})
            OR EXISTS (TABLE {t} EXCEPT ALL TABLE previous_{t}) THEN RAISE EXCEPTION 'Replay differs'; END IF; END $$;"""
            for t in TABLES
        )
    if empty_install:
        input_guard = "OR EXISTS(SELECT FROM brain.todos) OR EXISTS(SELECT FROM brain.intelligence_sources) OR EXISTS(SELECT FROM brain.intelligence_projects) OR EXISTS(SELECT FROM graph_identity_rehearsal.reference_map WHERE outcome IN ('missing','ambiguous','deferred'))"
    else:
        input_guard = "OR EXISTS(SELECT FROM graph_identity_rehearsal.cutover_reference_map WHERE cutover_outcome='missing' AND path<>'reply_id') OR EXISTS(SELECT FROM graph_identity_rehearsal.cutover_reference_map WHERE path='assignee' AND cutover_target_id IS NULL)"
    return (
        r"""\echo stage target
SELECT pg_advisory_lock(632704181) AS frozen \gset
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL TIME ZONE 'UTC';
SET LOCAL lock_timeout='10s';
SET LOCAL statement_timeout='8min';
SET LOCAL work_mem='64MB';
SET LOCAL search_path=pg_catalog;
DO $$ BEGIN
 IF obj_description(to_regnamespace('graph_identity_rehearsal'),'pg_namespace') IS DISTINCT FROM 'Digital Brain private typed identity rehearsal v1'
 """
        + input_guard
        + r""" THEN RAISE EXCEPTION 'Missing reviewed input'; END IF;
 IF to_regnamespace('graph_core_rehearsal') IS NULL THEN
  CREATE SCHEMA graph_core_rehearsal;
  COMMENT ON SCHEMA graph_core_rehearsal IS 'Digital Brain private graph foundation rehearsal v1';
 ELSIF obj_description(to_regnamespace('graph_core_rehearsal'),'pg_namespace') IS DISTINCT FROM 'Digital Brain private graph foundation rehearsal v1'
 THEN RAISE EXCEPTION 'Unrecognized destination'; END IF;
END $$;
REVOKE ALL ON SCHEMA graph_core_rehearsal FROM PUBLIC;
SET LOCAL search_path=graph_core_rehearsal,pg_catalog,pg_temp;
"""
        + before
        + "\n"
        + reset
        + source
        + "\n"
        + after
        + "\n"
        + metrics
        + "\nCOMMIT;\n"
    )


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--verify-repeat",
        action="store_true",
        help="Require exact equality to the previous foundation build",
    )
    args = parser.parse_args()
    sock = Path.home() / ".docker/run/docker.sock"
    if not sock.is_socket():
        sock = Path("/var/run/docker.sock")
    cmd = [
        "docker",
        "--host",
        "unix://" + str(sock),
        "exec",
        "-i",
        "memdb",
        "sh",
        "-c",
        'exec psql -X -qAt -f - -v VERBOSITY=sqlstate -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}"',
    ]
    result = subprocess.run(
        cmd, input=build(args.verify_repeat), text=True, capture_output=True, check=False
    )
    if result.returncode:
        stage = re.findall(r"^stage ([a-z_]+)$", result.stdout, re.M)
        code = re.findall(r"ERROR:\s+([0-9A-Z]{5})\b", result.stderr)
        line = re.findall(r"psql:<stdin>:([0-9]+):", result.stderr)
        raise SystemExit(
            f"Graph rehearsal failed at {stage[-1] if stage else 'connection'}, SQLSTATE {code[-1] if code else 'unknown'}, line {line[-1] if line else 'unknown'}"
        )
    counts = {}
    for line in result.stdout.splitlines():
        if re.fullmatch(r"stage [a-z_]+", line):
            continue
        name, _, value = line.partition("|")
        if name not in METRICS or name in counts or not re.fullmatch("[0-9]+", value):
            raise SystemExit("Unexpected output suppressed")
        counts[name] = int(value)
    if set(counts) != set(METRICS):
        raise SystemExit("Incomplete aggregate report")
    print(json.dumps(counts, indent=2, sort_keys=True))


if __name__ == "__main__":
    run()
