"""Read-only inventory of the Brain graph cutover, emitting only named integer aggregates.

Run from a checkout with Python 3 and a local Docker Engine:
    python3 backend/orchestrator/scripts/graph_migration_inventory.py > inventory.json
"""

import ast
import hashlib
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RETIRED = [
    "contact_relationships",
    "contact_group_members",
    "contact_places",
    "event_contacts",
    "document_contacts",
    "todo_contacts",
    "todo_events",
    "todo_places",
    "project_record_links",
    "knowledge_subjects",
    "knowledge_entities",
    "intelligence_knowledge",
    "intelligence_knowledge_revisions",
    "intelligence_task_evidence",
    "messaging_identity_links",
    "messaging_memberships",
    "event_photos",
    "event_photo_contacts",
]
KEPT = [
    "contacts",
    "contact_groups",
    "group_aliases",
    "places",
    "events",
    "documents",
    "todos",
    "intelligence_projects",
    "knowledge_summaries",
    "intelligence_sources",
    "user_facts",
    "messaging_accounts",
    "messaging_conversations",
    "messaging_messages",
    "messaging_revisions",
    "messaging_identities",
    "conversation_threads",
    "conversation_messages",
    "news_topics",
    "news_story_clusters",
    "news_story_mentions",
    "daily_briefings",
    "daily_briefing_news_items",
    "news_user_interactions",
    "news_user_profiles",
    "intelligence_proposals",
    "contact_enrichment_proposals",
    "proposed_events",
    "proposed_event_media",
    "proposed_event_ignores",
]
VIEWS = ["events_with_places", "project_members", "project_record_catalog"]


def lit(value):
    return "'" + value.replace("'", "''") + "'"


def build():
    statements = [
        r"\set ON_ERROR_STOP on",
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;",
        "SET LOCAL search_path TO brain, public;",
        "SET LOCAL row_security TO off;",
        "SET LOCAL statement_timeout TO '120s';",
        "SET LOCAL lock_timeout TO '3s';",
    ]
    keys = set()

    def section(name):
        statements.append(r"\echo section " + name)

    def query(label, expression):
        assert label not in keys
        keys.add(label)
        statements.append(f"SELECT {lit(label)}, ({expression})::bigint;")

    def only(condition):
        statements.extend([f"SELECT ({condition}) AS enabled \\gset", r"\if :enabled"])

    def end():
        statements.append(r"\endif")

    section("target")
    only(
        "to_regclass('brain.contacts') IS NOT NULL AND to_regclass('brain.intelligence_sources') IS NOT NULL AND to_regclass('brain.schema_migrations') IS NOT NULL"
    )
    tables = RETIRED + KEPT
    section("catalog")
    for schema in ("brain", "public"):
        for relkind, label in (("r", "tables"), ("v", "views")):
            query(
                f"catalog.{schema}.{label}",
                f"SELECT count(*) FROM pg_class WHERE relnamespace=to_regnamespace('{schema}') AND relkind='{relkind}'",
            )
    query(
        "catalog.btree_gist_installed",
        "SELECT count(*) FROM pg_extension WHERE extname='btree_gist'",
    )
    query(
        "catalog.row_security_enabled_manifests",
        "SELECT count(*) FROM pg_class WHERE relrowsecurity AND oid IN ("
        + ",".join("to_regclass(" + lit(t) + ")" for t in tables)
        + ")",
    )
    for name in tables + VIEWS:
        section(name)
        for schema in ("brain", "public"):
            query(
                f"exists.{schema}.{name}",
                f"(to_regclass('{schema}.{name}') IS NOT NULL)::int",
            )
        only(f"to_regclass('{name}') IS NOT NULL")
        query(f"rows.{name}", f"SELECT count(*) FROM {name}")
        end()
    section("ledger")
    migrations = sorted(
        (ROOT / "backend/orchestrator/db_migrations").glob("[0-9][0-9][0-9][0-9]_*.sql")
    )
    assert migrations, "Missing repository migration files"
    values = ",".join(
        "("
        + ",".join(map(lit, (p.name[:4], p.name, hashlib.sha256(p.read_bytes()).hexdigest())))
        + ")"
        for p in migrations
    )
    expected = f"(VALUES {values}) AS repo(version,filename,checksum)"
    for schema in ("brain", "public"):
        only(
            f"(SELECT count(*)=3 FROM pg_attribute WHERE attrelid=to_regclass('{schema}.schema_migrations') AND attname IN ('version','filename','checksum') AND NOT attisdropped)"
        )
        joined = f"FROM {expected} FULL JOIN {schema}.schema_migrations db ON repo.version=db.version::text"
        for label, predicate in {
            "exact": "db.filename=repo.filename AND db.checksum=repo.checksum",
            "different": "db.version IS NOT NULL AND repo.version IS NOT NULL AND (db.filename,db.checksum) IS DISTINCT FROM (repo.filename,repo.checksum)",
            "absent": "db.version IS NULL",
            "extra": "repo.version IS NULL",
        }.items():
            query(
                f"ledger.{schema}.{label}",
                f"SELECT count(*) {joined} WHERE {predicate}",
            )
        end()
    section("dependencies")
    ids = ",".join(f"to_regclass('{t}')" for t in RETIRED)
    for label, expr in {
        "foreign_keys_touching": f"SELECT count(*) FROM pg_constraint WHERE contype='f' AND (conrelid IN ({ids}) OR confrelid IN ({ids}))",
        "unvalidated_fks_touching": f"SELECT count(*) FROM pg_constraint WHERE contype='f' AND NOT convalidated AND (conrelid IN ({ids}) OR confrelid IN ({ids}))",
        "user_triggers_on_retiring": f"SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal AND tgrelid IN ({ids})",
        "dependent_views": f"SELECT count(DISTINCT r.ev_class) FROM pg_depend d JOIN pg_rewrite r ON d.classid='pg_rewrite'::regclass AND r.oid=d.objid WHERE d.refclassid='pg_class'::regclass AND d.refobjid IN ({ids})",
        "json_or_array_columns": "SELECT count(*) FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid JOIN pg_class c ON c.oid=a.attrelid WHERE c.relnamespace=to_regnamespace('brain') AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped AND (t.typname IN ('json','jsonb') OR t.typcategory='A')",
    }.items():
        query("dependencies." + label, expr)
    # Check each actual FK for dangling keys, including composite event-photo endpoints.
    # Emit one number per constraint under a constant label; no key values leave PostgreSQL.
    section("foreign_keys")
    fk_query = f"""SELECT format('SELECT ''fk_violations'',count(*) FROM %I.%I c WHERE %s AND NOT EXISTS (SELECT 1 FROM %I.%I p WHERE %s);',
        nc.nspname,c.relname,string_agg(format('c.%I IS NOT NULL',ca.attname),' AND ' ORDER BY k.ord),
        np.nspname,p.relname,string_agg(format('c.%I=p.%I',ca.attname,pa.attname),' AND ' ORDER BY k.ord))
        FROM pg_constraint f JOIN pg_class c ON c.oid=f.conrelid JOIN pg_namespace nc ON nc.oid=c.relnamespace
        JOIN pg_class p ON p.oid=f.confrelid JOIN pg_namespace np ON np.oid=p.relnamespace
        CROSS JOIN LATERAL unnest(f.conkey,f.confkey) WITH ORDINALITY AS k(cid,pid,ord)
        JOIN pg_attribute ca ON ca.attrelid=c.oid AND ca.attnum=k.cid
        JOIN pg_attribute pa ON pa.attrelid=p.oid AND pa.attnum=k.pid
        WHERE f.contype='f' AND (c.oid IN ({ids}) OR p.oid IN ({ids}))
        GROUP BY f.oid,nc.nspname,c.relname,np.nspname,p.relname"""
    statements.append(fk_query + r" \gexec")

    def checks(group, source, predicates):
        section(group)
        for name, predicate in predicates.items():
            query(group + "." + name, f"SELECT count(*) FROM {source} WHERE {predicate}")

    checks(
        "roles",
        "contact_relationships",
        {
            "missing_reciprocal": "NULLIF(btrim(reciprocal_type),'') IS NULL",
            "self": "from_contact_id=to_contact_id",
        },
    )
    query(
        "roles.distinct_oriented_pairs",
        "SELECT count(*) FROM (SELECT DISTINCT lower(btrim(relationship_type)),lower(btrim(reciprocal_type)) FROM contact_relationships) x",
    )
    query(
        "roles.multiple_rows_per_contact_pair",
        "SELECT count(*) FROM (SELECT 1 FROM contact_relationships GROUP BY least(from_contact_id,to_contact_id),greatest(from_contact_id,to_contact_id) HAVING count(*)>1) x",
    )
    checks(
        "venues",
        "events",
        {
            "populated": "place_id IS NOT NULL",
            "dangling": "place_id IS NOT NULL AND NOT EXISTS (SELECT FROM places p WHERE p.place_id=events.place_id)",
        },
    )
    checks(
        "tasks",
        "todos t LEFT JOIN intelligence_projects p ON p.project_id=t.project_id",
        {
            "project_links": "t.project_id IS NOT NULL",
            "installation_visible": "coalesce(p.user_email,t.analysis_owner) IS NULL",
            "different_project_and_analysis_owner": "p.user_email IS NOT NULL AND t.analysis_owner IS NOT NULL AND p.user_email<>t.analysis_owner",
            "owner_from_project_only": "p.user_email IS NOT NULL AND t.analysis_owner IS NULL",
            "unknown_assignee": "t.assignee_kind='unknown'",
            "user_without_identifiable_owner": "t.assignee_kind='user' AND t.assignee_ref IS NULL AND coalesce(p.user_email,t.analysis_owner) IS NULL",
            "contact_assignee_unresolved": "t.assignee_kind='contact' AND NOT EXISTS (SELECT FROM contacts c WHERE c.contact_id=t.assignee_ref)",
            "identity_assignee_unresolved": "t.assignee_kind='identity' AND NOT EXISTS (SELECT FROM messaging_identities i WHERE i.identity_id=t.assignee_ref)",
        },
    )
    checks(
        "project",
        "project_record_links l JOIN intelligence_projects p USING(project_id) LEFT JOIN project_record_catalog c ON (c.kind,c.record_id)=(l.kind,l.record_id)",
        {
            "missing_from_catalog": "c.record_id IS NULL",
            "private_owner_mismatch": "c.owner_email IS NOT NULL AND c.owner_email<>p.user_email",
        },
    )
    query(
        "project.multiple_memberships",
        "SELECT count(*) FROM (SELECT kind,record_id FROM project_members GROUP BY kind,record_id HAVING count(*)>1) g",
    )
    checks(
        "knowledge",
        "intelligence_knowledge",
        {
            "deleted": "deleted_at IS NOT NULL",
            "inferred": "inferred",
            "conflicted": "status='conflicted'",
            "uncertain": "status='uncertain'",
            "historical": "status='historical'",
            "no_world_bounds": "valid_from IS NULL AND valid_until IS NULL",
            "missing_primary_subject_link": "NOT EXISTS (SELECT FROM knowledge_subjects s WHERE s.knowledge_id=intelligence_knowledge.knowledge_id AND s.subject_ref=intelligence_knowledge.subject_ref)",
        },
    )
    query(
        "knowledge.multi_subject_facts",
        "SELECT count(*) FROM (SELECT knowledge_id FROM knowledge_subjects GROUP BY knowledge_id HAVING count(*)>1) g",
    )
    unresolved = """knowledge_subjects s JOIN intelligence_knowledge k USING(knowledge_id)"""
    unbound = """s.subject_ref NOT IN ('self','general') AND NOT EXISTS (SELECT FROM contacts c WHERE 'contact:'||c.contact_id=s.subject_ref)
        AND NOT EXISTS (SELECT FROM messaging_identities i JOIN messaging_accounts a USING(account_id) WHERE 'identity:'||i.identity_id=s.subject_ref AND a.user_email=k.user_email)
        AND NOT EXISTS (SELECT FROM knowledge_entities e WHERE e.entity_ref=s.subject_ref AND e.user_email=k.user_email AND e.entity_ref LIKE 'entity:%')"""
    checks("subjects", unresolved, {"without_resolvable_target": unbound})
    for key, clause in {
        "distinct_refs": "DISTINCT (k.user_email,s.subject_ref)",
        "affected_facts": "DISTINCT k.knowledge_id",
    }.items():
        query(
            "subjects.unresolved_" + key,
            f"SELECT count({clause}) FROM {unresolved} WHERE {unbound}",
        )
    for key, clause in {
        "raw_contact_match": "EXISTS (SELECT FROM contacts c WHERE c.contact_id=s.subject_ref)",
        "catalog_only": "EXISTS (SELECT FROM knowledge_entities e WHERE (e.user_email,e.entity_ref)=(k.user_email,s.subject_ref))",
        "contact_form": "s.subject_ref LIKE 'contact:%'",
        "identity_form": "s.subject_ref LIKE 'identity:%'",
        "entity_form": "s.subject_ref LIKE 'entity:%'",
        "is_primary": "s.subject_ref=k.subject_ref",
    }.items():
        query(
            "subjects.unresolved_" + key,
            f"SELECT count(*) FROM {unresolved} WHERE ({unbound}) AND ({clause})",
        )
    checks(
        "facts",
        "user_facts f",
        {
            "hard": "fact_mode='hard_rule'",
            "soft_unimported": "fact_mode='soft' AND NOT EXISTS (SELECT FROM intelligence_knowledge k WHERE (k.user_email,k.legacy_fact_id)=(f.user_email,f.fact_id))",
        },
    )
    checks(
        "sources",
        "intelligence_sources",
        {
            "historical": "historical",
            "missing_source_time": "NULLIF(payload->>'sent_at','') IS NULL",
            "installation_scope": "owner_email IS NULL",
        },
    )
    query(
        "sources.multi_snapshot_roots",
        "SELECT count(*) FROM (SELECT 1 FROM intelligence_sources GROUP BY kind,entity_id,owner_email HAVING count(*)>1) g",
    )
    checks(
        "identity",
        "messaging_identities",
        {
            "current_links": "contact_id IS NOT NULL",
            "missing_origin": "contact_id IS NOT NULL AND link_origin IS NULL",
        },
    )
    checks(
        "identity_history",
        "messaging_identity_links l",
        {
            "missing_old_contact": "old_contact_id IS NOT NULL AND NOT EXISTS (SELECT FROM contacts c WHERE c.contact_id=l.old_contact_id)",
            "missing_new_contact": "new_contact_id IS NOT NULL AND NOT EXISTS (SELECT FROM contacts c WHERE c.contact_id=l.new_contact_id)",
        },
    )
    checks(
        "messages",
        "messaging_messages",
        {
            "forwarded": "forwarded",
            "deleted": "deleted",
            "replies": "reply_id IS NOT NULL",
        },
    )
    query(
        "messages.unresolved_reply",
        "SELECT count(*) FROM messaging_messages m WHERE m.reply_id IS NOT NULL AND NOT EXISTS (SELECT FROM messaging_messages p WHERE (p.account_id,p.conversation_id,p.external_id)=(m.account_id,m.conversation_id,m.reply_id))",
    )
    query(
        "messages.ambiguous_reply",
        "SELECT count(*) FROM messaging_messages m JOIN (SELECT account_id,conversation_id,external_id FROM messaging_messages GROUP BY 1,2,3 HAVING count(*)>1) p ON (p.account_id,p.conversation_id,p.external_id)=(m.account_id,m.conversation_id,m.reply_id)",
    )
    query(
        "assets.attached_to_several_events",
        "SELECT count(*) FROM (SELECT immich_asset_id FROM event_photos GROUP BY 1 HAVING count(*)>1) g",
    )
    for table in (
        "intelligence_proposals",
        "contact_enrichment_proposals",
        "proposed_events",
    ):
        checks(
            "workflow." + table,
            table,
            {
                status: f"status='{status}'"
                for status in ("pending", "accepted", "dismissed", "expired")
            },
        )
    checks(
        "proposed_contact_ids",
        "proposed_events p CROSS JOIN LATERAL unnest(p.suggested_contact_ids) s(ref)",
        {
            "total": "true",
            "unresolved": "NOT EXISTS (SELECT FROM contacts c WHERE c.contact_id=s.ref)",
        },
    )
    owners = [
        "SELECT user_email,evidence AS refs FROM " + t
        for t in (
            "intelligence_knowledge",
            "intelligence_projects",
            "intelligence_proposals",
            "intelligence_task_evidence",
        )
    ]
    owners += [
        "SELECT user_email,resolution_evidence FROM intelligence_proposals WHERE resolution_evidence IS NOT NULL",
        "SELECT k.user_email,r.snapshot->'evidence' FROM intelligence_knowledge_revisions r JOIN intelligence_knowledge k USING(knowledge_id)",
    ]
    bags = "(" + " UNION ALL ".join(owners) + ") b"
    checks(
        "citation_collections",
        bags,
        {
            "non_array_or_missing": "jsonb_typeof(refs) IS DISTINCT FROM 'array'",
            "empty": "refs='[]'::jsonb",
        },
    )
    citation_source = (
        bags
        + """ CROSS JOIN LATERAL jsonb_array_elements(CASE WHEN jsonb_typeof(b.refs)='array' THEN b.refs ELSE '[]' END) AS e(item)
        LEFT JOIN intelligence_sources s ON s.source_id=CASE WHEN pg_input_is_valid(e.item->>'source_id','bigint') THEN (e.item->>'source_id')::bigint END"""
    )
    checks(
        "citations",
        citation_source,
        {
            "entries": "true",
            "missing_source": "s.source_id IS NULL",
            "private_owner_mismatch": "s.owner_email IS NOT NULL AND s.owner_email<>b.user_email",
            "missing_passage_text": "nullif(e.item->>'quote','') IS NULL",
        },
    )
    checks(
        "resolution",
        "intelligence_proposals",
        {
            "objects": "jsonb_typeof(resolution_evidence)='object'",
            "contact_receipts": "kind='contact_change' AND jsonb_typeof(resolution_evidence)='object' AND resolution_evidence ? 'contacts'",
            "arrays": "jsonb_typeof(resolution_evidence)='array'",
        },
    )
    checks(
        "revisions",
        "intelligence_knowledge_revisions",
        {
            "no_array_basis": "jsonb_typeof(snapshot->'evidence') IS DISTINCT FROM 'array'",
            "has_stored_version": "snapshot ? 'revision'",
            "has_stored_subject": "snapshot ? 'subject_ref'",
        },
    )
    checks(
        "workspace",
        "conversation_threads",
        {"nonempty": "active_workspace <> '{}'::jsonb"},
    )
    checks(
        "sources_missing_time",
        "intelligence_sources",
        {
            kind: f"NULLIF(payload->>'sent_at','') IS NULL AND kind='{kind}'"
            for kind in (
                "legacy_fact",
                "manual_fact",
                "contact_note",
                "message",
                "event",
                "document",
                "chat",
            )
        },
    )
    checks(
        "source_backing",
        "intelligence_sources s",
        {
            "missing_message": "kind='message' AND NOT EXISTS (SELECT FROM messaging_messages m WHERE m.message_id=s.entity_id)",
            "missing_event": "kind='event' AND NOT EXISTS (SELECT FROM events e WHERE e.id=s.entity_id)",
            "missing_document": "kind='document' AND NOT EXISTS (SELECT FROM documents d WHERE d.document_id=s.entity_id)",
            "missing_chat": "kind='chat' AND NOT EXISTS (SELECT FROM conversation_messages m WHERE m.message_id::text=s.entity_id)",
            "missing_contact_note": "kind='contact_note' AND NOT EXISTS (SELECT FROM contacts c WHERE c.contact_id=s.entity_id)",
        },
    )
    checks(
        "visibility",
        "todos t LEFT JOIN intelligence_projects p USING(project_id)",
        {
            "nonpublic_task_detail_by_id": "coalesce(p.user_email,t.analysis_owner) IS NOT NULL",
            "catalog_disagrees": "NOT EXISTS (SELECT FROM project_record_catalog c WHERE c.kind='task' AND c.record_id=t.todo_id AND c.owner_email IS NOT DISTINCT FROM coalesce(p.user_email,t.analysis_owner))",
        },
    )
    query(
        "dependencies.functions_naming_retiring",
        "SELECT count(*) FROM pg_proc WHERE pronamespace=to_regnamespace('brain') AND prosrc ~* "
        + lit(r"\m(" + "|".join(RETIRED) + r")\M"),
    )
    query(
        "catalog.btree_gist_available",
        "SELECT count(*) FROM pg_available_extensions WHERE name='btree_gist'",
    )
    query(
        "catalog.manifest_table_bytes",
        "SELECT sum(pg_total_relation_size(oid)) FROM pg_class WHERE oid IN ("
        + ",".join("to_regclass(" + lit(t) + ")" for t in tables)
        + ")",
    )
    query(
        "catalog.retiring_table_bytes",
        f"SELECT sum(pg_total_relation_size(oid)) FROM pg_class WHERE oid IN ({ids})",
    )
    # Early catalogs admitted resolved references besides the current entity: form.
    # An owner-scoped catalog match can preserve an identity even without a native target.
    native_prefixes = {
        "event": ("events", "id"),
        "document": ("documents", "document_id"),
        "project": ("intelligence_projects", "project_id"),
        "place": ("places", "place_id"),
    }
    for kind, (table, pk) in native_prefixes.items():
        owner_check = " AND n.user_email=k.user_email" if kind == "project" else ""
        query(
            f"subjects.additional_native_{kind}",
            f"SELECT count(*) FROM {unresolved} WHERE ({unbound}) AND EXISTS (SELECT FROM {table} n WHERE '{kind}:'||n.{pk}=s.subject_ref{owner_check})",
        )
    for kind in (
        "person",
        "organization",
        "product",
        "device",
        "software",
        "game",
        "topic",
        "place",
        "project",
        "event",
        "document",
    ):
        query(
            "subjects.catalog_kind_" + kind,
            f"SELECT count(*) FROM {unresolved} WHERE ({unbound}) AND EXISTS (SELECT FROM knowledge_entities e WHERE (e.user_email,e.entity_ref)=(k.user_email,s.subject_ref) AND e.kind={lit(kind)})",
        )
    receipt_map = """intelligence_proposals p CROSS JOIN LATERAL
        jsonb_each_text(CASE WHEN jsonb_typeof(resolution_evidence->'contacts')='object' THEN resolution_evidence->'contacts' ELSE '{}'::jsonb END) m(ref,target)"""
    checks(
        "receipt_contacts",
        receipt_map,
        {
            "entries": "true",
            "missing_contact": "NOT EXISTS (SELECT FROM contacts c WHERE c.contact_id=m.target)",
        },
    )
    query(
        "sources.distinct_scoped_roots",
        "SELECT count(*) FROM (SELECT DISTINCT kind,entity_id,owner_email FROM intelligence_sources) g",
    )
    section("catalog_scope")
    declared = set()
    ddl_files = [
        ROOT / "backend/db/init.sql",
        *migrations,
        *sorted((ROOT / "backend/robot-gateway/db_migrations").glob("*.sql")),
    ]
    for path in ddl_files:
        code = re.sub(r"--[^\n]*", "", path.read_text())
        declared.update(
            m.lower()
            for m in re.findall(
                r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:brain\.)?([a-z_][a-z_0-9]*)",
                code,
                re.I,
            )
        )
    declared.update(
        ("schema_migrations", "robot_gateway_migrations")
    )  # Created by the two migration runners.
    names = ",".join(map(lit, sorted(declared)))
    query(
        "catalog.brain_tables_without_repo_create",
        f"SELECT count(*) FROM pg_class WHERE relnamespace=to_regnamespace('brain') AND relkind IN ('r','p') AND relname NOT IN ({names})",
    )
    query(
        "catalog.brain_tables_besides_manifest",
        "SELECT count(*) FROM pg_class WHERE relnamespace=to_regnamespace('brain') AND relkind IN ('r','p') AND relname NOT IN ("
        + ",".join(map(lit, tables))
        + ")",
    )
    query(
        "catalog.manifest_relations_outside_brain",
        "SELECT count(*) FROM (VALUES "
        + ",".join("(" + lit(t) + ")" for t in tables + VIEWS)
        + ") v(name) WHERE to_regclass('brain.'||name) IS NULL",
    )
    query(
        "catalog.schema_name_overlaps",
        "SELECT count(*) FROM pg_class a JOIN pg_class b USING(relname) WHERE a.relnamespace=to_regnamespace('brain') AND b.relnamespace=to_regnamespace('public') AND a.relkind IN ('r','p','v') AND b.relkind IN ('r','p','v')",
    )
    section("roles_vocabulary")
    contacts_module = ast.parse((ROOT / "backend/orchestrator/contacts.py").read_text())
    mapping_func = next(
        node
        for node in contacts_module.body
        if isinstance(node, ast.FunctionDef) and node.name == "get_relationship_type_mappings"
    )
    mapping = ast.literal_eval(
        next(node.value for node in mapping_func.body if isinstance(node, ast.Return))
    )
    vocabulary = set(mapping).union(word for words in mapping.values() for word in words)
    known = ",".join(map(lit, sorted(vocabulary)))
    query(
        "roles.outside_lookup_vocabulary",
        f"SELECT count(*) FROM contact_relationships WHERE lower(btrim(relationship_type)) NOT IN ({known}) OR lower(btrim(reciprocal_type)) NOT IN ({known})",
    )
    query(
        "roles.distinct_pairs_outside_lookup_vocabulary",
        f"SELECT count(*) FROM (SELECT DISTINCT lower(btrim(relationship_type)),lower(btrim(reciprocal_type)) FROM contact_relationships WHERE lower(btrim(relationship_type)) NOT IN ({known}) OR lower(btrim(reciprocal_type)) NOT IN ({known})) g",
    )
    section("task_status")
    for scope, owner_filter in {
        "shared": "coalesce(p.user_email,t.analysis_owner) IS NULL",
        "owned": "coalesce(p.user_email,t.analysis_owner) IS NOT NULL",
    }.items():
        status = "lower(btrim(coalesce(t.status,'')))"
        for label, condition in {
            "completed": f"{status} IN ('completed','complete','done','accomplished','closed')",
            "cancelled": f"{status}='cancelled'",
            "other": f"{status} NOT IN ('completed','complete','done','accomplished','closed','cancelled')",
        }.items():
            query(
                f"task_status.{scope}.{label}",
                f"SELECT count(*) FROM todos t LEFT JOIN intelligence_projects p USING(project_id) WHERE {owner_filter} AND {condition}",
            )
    # Use the same reviewed spelling/role dictionary on either end of the edge.
    aliases = json.loads(
        (ROOT / "backend/orchestrator/graph_cutover/contact_role_aliases.json").read_text()
    )
    if set(aliases) & set(aliases.values()):
        raise ValueError("A canonical contact role must not itself be an alias")
    values = ",".join(f"({lit(alias)},{lit(role)})" for alias, role in sorted(aliases.items()))
    pairs = f"""(SELECT r.from_contact_id,r.to_contact_id,r.a,r.b,coalesce(x.role,r.a) a2,coalesce(y.role,r.b) b2
        FROM (SELECT from_contact_id,to_contact_id,lower(btrim(relationship_type)) a,lower(btrim(reciprocal_type)) b
              FROM contact_relationships) r
        LEFT JOIN (VALUES {values}) x(alias,role) ON x.alias=r.a
        LEFT JOIN (VALUES {values}) y(alias,role) ON y.alias=r.b) roles"""
    query(
        "roles.alias_changed_rows",
        f"SELECT count(*) FROM {pairs} WHERE (a,b) IS DISTINCT FROM (a2,b2)",
    )
    query("roles.canonical_oriented_pairs", f"SELECT count(DISTINCT (a2,b2)) FROM {pairs}")
    query(
        "roles.pairs_coinciding_after_aliases",
        f"""SELECT count(*) FROM
        (SELECT 1 FROM {pairs} GROUP BY from_contact_id,to_contact_id,a2,b2
         HAVING count(DISTINCT (a,b))>1) candidates""",
    )
    end()  # Target fingerprint guard.
    statements.append("ROLLBACK;")
    return "\n".join(statements), keys


def run():
    sql, keys = build()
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
        'export PGOPTIONS="-c default_transaction_read_only=on"; '
        'exec psql -X -qAt -v VERBOSITY=sqlstate -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "${POSTGRES_DB:-$POSTGRES_USER}"',
    ]
    result = subprocess.run(command, input=sql, text=True, capture_output=True, check=False)
    current = "connection"
    values = {}
    fk_counts = []
    for line in result.stdout.splitlines():
        if line.startswith("section ") and re.fullmatch(r"[a-z_.]+", line[8:]):
            current = line[8:]
            continue
        key, sep, number = line.partition("|")
        if (
            not sep
            or not number.isascii()
            or not number.isdigit()
            or (key not in keys and key != "fk_violations")
        ):
            raise SystemExit("Unexpected inventory output; raw output suppressed")
        if key == "fk_violations":
            fk_counts.append(int(number))
        elif key in values:
            raise SystemExit("Repeated aggregate label")
        else:
            values[key] = int(number)
    if result.returncode:
        # Never forward a PostgreSQL error detail that could contain a row value.
        codes = re.findall(r"ERROR:\s+([0-9A-Z]{5})\b", result.stderr)
        raise SystemExit(
            f"Inventory failed in {current}; SQLSTATE {codes[-1] if codes else 'unavailable'}"
        )
    if "ledger.brain.exact" not in values:
        raise SystemExit("Required Brain schema or ledger unavailable")
    if len(fk_counts) != values.get("dependencies.foreign_keys_touching"):
        raise SystemExit("Incomplete FK coverage")
    values["dependencies.dangling_fk_references"] = sum(fk_counts)
    values["dependencies.fks_with_dangling_references"] = sum(n > 0 for n in fk_counts)
    print(json.dumps(values, indent=2, sort_keys=True))


if __name__ == "__main__":
    run()
