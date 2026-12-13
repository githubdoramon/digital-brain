"""Authenticated task commands. The native write, graph version and receipt share a transaction."""

import hashlib
import json
from datetime import datetime
from uuid import uuid4

import psycopg
from psycopg.types.json import Jsonb

import db
import graph_task_link_reads as task_links
from observability import learning_activity


class TaskConflict(Exception):
    def __init__(self, reason="task_changed", status=409):
        self.reason = reason
        self.status = status
        super().__init__(reason)


def enabled():
    return bool(db.GRAPH_TASK_SCHEMA)


def bind(cur, owner):
    if not owner:
        raise TaskConflict("task_unavailable", 403)
    db.bind_graph_owner(cur, owner)


def lock(cur, namespace, key):
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        (json.dumps([namespace, key]),),
    )


def readable(cur, nodes):
    cur.execute("SELECT graph_can_read_nodes(%s::bigint[]) AS allowed", (nodes,))
    return cur.fetchone()["allowed"]


def native_node(cur, relation, key):
    cur.execute(
        "SELECT node_id FROM graph_node_origins WHERE relation=%s AND row_key=jsonb_build_array(%s::text)",
        (relation, key),
    )
    row = cur.fetchone()
    return row and row["node_id"]


def task_access(cur, owner, todo_id):
    cur.execute("SELECT * FROM todos WHERE todo_id=%s FOR UPDATE", (todo_id,))
    task = cur.fetchone()
    node = native_node(cur, "todos", todo_id)
    if task or node:
        if (
            not task
            or not node
            or task["owner_email"] != owner
            or not readable(cur, [node])
        ):
            raise TaskConflict("task_unavailable", 404)
    return task, node


def new_task(cur, todo_id, scope):
    existing = native_node(cur, "todos", todo_id)
    if existing is not None:
        return existing
    cur.execute("SELECT graph_new_node('task',%s) AS node", (scope,))
    node = cur.fetchone()["node"]
    cur.execute(
        "INSERT INTO graph_node_origins VALUES('todos',jsonb_build_array(%s::text),%s)",
        (todo_id, node),
    )
    return node


def target_node(cur, scope, kind, ref):
    if kind == "user" and ref is None:
        cur.execute(
            "SELECT node_id FROM graph_nodes WHERE scope_id=%s AND kind='principal'",
            (scope,),
        )
        row = cur.fetchone()
        target = row and row["node_id"]
    elif kind in ("contact", "identity") and ref:
        table = "contacts" if kind == "contact" else "messaging_identities"
        # Require a surviving native target as well as an authorized graph node.
        if kind == "contact":
            cur.execute("SELECT 1 FROM contacts WHERE contact_id=%s FOR SHARE", (ref,))
        else:
            cur.execute(
                """SELECT 1 FROM messaging_identities i JOIN messaging_accounts a USING(account_id)
              WHERE i.identity_id=%s AND a.user_email=current_setting('brain.graph_viewer') FOR SHARE OF i,a""",
                (ref,),
            )
        target = native_node(cur, table, ref) if cur.fetchone() else None
    else:
        target = None
    if target is None or not readable(cur, [target]):
        raise TaskConflict("assignee_unavailable", 404)
    return target


def assign(cur, node, target, expected, origin, proof=()):
    try:
        cur.execute(
            "SELECT * FROM graph_assign_task(%s,%s,%s,%s,%s,%s,%s)",
            (
                node,
                target,
                expected[0] if expected else None,
                expected[1] if expected else None,
                expected is None,
                origin,
                Jsonb(list(proof)),
            ),
        )
    except psycopg.Error as exc:
        if exc.sqlstate == "42501":
            raise TaskConflict("assignment_unavailable", 403) from exc
        if exc.sqlstate == "P4001":
            raise TaskConflict("task_changed") from exc
        raise
    return dict(cur.fetchone())


def begin(cur, owner, todo_id, operation, key, payload):
    bind(cur, owner)
    try:
        cur.execute("SELECT graph_task_actor() AS scope")
    except psycopg.errors.InsufficientPrivilege as exc:
        raise TaskConflict("task_unavailable", 403) from exc
    scope = cur.fetchone()["scope"]
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    lock(cur, "graph_task_request", [scope, operation, key])
    lock(cur, "graph_task", todo_id)
    task, node = task_access(cur, owner, todo_id)
    cur.execute(
        """SELECT digest,subject_id,assertion_id AS assignment_id,assertion_version AS assignment_version FROM graph_write_receipts WHERE actor_scope=%s AND operation=%s AND request_key=%s""",
        (scope, operation, key),
    )
    prior = cur.fetchone()
    if prior:
        if prior["digest"] != digest or prior["subject_id"] != node:
            raise TaskConflict("request_key_reused")
        if prior["assignment_id"]:
            cur.execute(
                "SELECT graph_can_read_version(%s,%s) AS permitted",
                (prior["assignment_id"], prior["assignment_version"]),
            )
            if not cur.fetchone()["permitted"]:
                raise TaskConflict("task_unavailable", 404)
    return scope, digest, task, node, prior


def finish(cur, scope, operation, key, digest, node, assignment):
    cur.execute(
        """INSERT INTO graph_write_receipts
        (actor_scope,operation,request_key,digest,subject_id,assertion_id,assertion_version)
        VALUES(%s,%s,%s,%s,%s,%s,%s)""",
        (
            scope,
            operation,
            key,
            digest,
            node,
            assignment.get("assignment_id"),
            assignment.get("assignment_version"),
        ),
    )


def manual(cur, owner, todo):
    from todos import _replace_todo_links, normalize_todo_status

    bind(cur, owner)
    todo.todo_id = db.personal_record_key(cur, "todos", todo.todo_id)
    operation = "manual_task"
    key = todo.operation_id or (todo.todo_id if todo.create_only else str(uuid4()))
    scope, digest, task, node, prior = begin(
        cur, owner, todo.todo_id, operation, key, todo.model_dump(mode="json")
    )
    if prior:
        return
    status = normalize_todo_status(todo.status)
    assignment = {}
    if task:
        if todo.create_only or todo.assignee is not None:
            raise TaskConflict("task_already_exists")
        if not todo.operation_id and (
            task["description"],
            task["status"],
            task["due_date"],
        ) == (todo.description, status, todo.due_date):
            cur.execute(
                f"""SELECT
                ARRAY(SELECT contact_id FROM {task_links.CONTACTS} WHERE todo_id=%s ORDER BY contact_id) AS contacts,
                ARRAY(SELECT event_id FROM {task_links.EVENTS} WHERE todo_id=%s ORDER BY event_id) AS events,
                ARRAY(SELECT place_id FROM {task_links.PLACES} WHERE todo_id=%s ORDER BY place_id) AS places""",
                (todo.todo_id,) * 3,
            )
            links = cur.fetchone()
            if all(
                sorted(set(requested or [])) == links[name]
                for name, requested in (
                    ("contacts", todo.contact_ids),
                    ("events", todo.event_ids),
                    ("places", todo.place_ids),
                )
            ):
                return
        cur.execute(
            """UPDATE todos SET description=%s,status=%s,due_date=%s,updated_at=clock_timestamp()
                       WHERE todo_id=%s""",
            (todo.description, status, todo.due_date, todo.todo_id),
        )
    else:
        kind, ref = (todo.assignee.kind, todo.assignee.ref) if todo.assignee else ("user", None)
        target = target_node(cur, scope, kind, ref)
        cur.execute(
            """INSERT INTO todos(todo_id,description,status,due_date) VALUES(%s,%s,%s,%s)""",
            (todo.todo_id, todo.description, status, todo.due_date),
        )
        node = new_task(cur, todo.todo_id, scope)
        assignment = assign(cur, node, target, None, "manual_create")
    _replace_todo_links(
        cur,
        todo.todo_id,
        todo.contact_ids or [],
        todo.event_ids or [],
        todo.place_ids or [],
    )
    finish(cur, scope, operation, key, digest, node, assignment)


def change_link(cur, todo, predicate, target, adding):
    try:
        cur.execute("SELECT graph_task_link(%s,%s,%s,%s)", (todo, predicate, target, adding))
    except psycopg.errors.InsufficientPrivilege as exc:
        raise TaskConflict("association_unavailable", 404) from exc


def replace_links(cur, todo, contacts, events, places):
    cur.execute("SELECT predicate,record_id FROM graph_task_links WHERE todo_id=%s", (todo,))
    existing = {(r["predicate"], r["record_id"]) for r in cur.fetchall()}
    requested = {
        (pred, ident)
        for pred, ids in (
            ("TASK_CONTACT", contacts),
            ("TASK_EVENT", events),
            ("TASK_PLACE", places),
        )
        for ident in ids
        if ident
    }
    for predicate, record in sorted(existing - requested):
        change_link(cur, todo, predicate, record, False)
    for predicate, record in sorted(requested - existing):
        change_link(cur, todo, predicate, record, True)


def reassign(cur, owner, todo_id, cmd):
    operation = "reassign_task"
    scope, digest, task, node, prior = begin(
        cur,
        owner,
        todo_id,
        operation,
        cmd.operation_id,
        [todo_id, cmd.model_dump(mode="json")],
    )
    if not task:
        raise TaskConflict("task_unavailable", 404)
    if prior:
        return {k: prior[k] for k in ("assignment_id", "assignment_version")}
    target = target_node(cur, scope, cmd.assignee.kind, cmd.assignee.ref)
    result = assign(
        cur,
        node,
        target,
        (cmd.expected_assignment_id, cmd.expected_version),
        "manual_reassignment",
    )
    if result["assignment_id"] != cmd.expected_assignment_id:
        cur.execute(
            """UPDATE todos SET intelligence_manual_at=clock_timestamp(),updated_at=clock_timestamp()
                       WHERE todo_id=%s""",
            (todo_id,),
        )
    finish(cur, scope, operation, cmd.operation_id, digest, node, result)
    return result


def assignment_reads(cur, owner, ids):
    """Return only visible tasks. A separately inaccessible assignment has no metadata."""
    if not owner or not ids:
        return {}
    bind(cur, owner)
    learning_activity.execute(
        cur, "context_task_assignments",
        """WITH candidates AS MATERIALIZED (
        SELECT requested.todo_id,o.node_id
        FROM (SELECT DISTINCT unnest(%s::text[]) AS todo_id) requested
        JOIN graph_node_origins o
          ON o.relation='todos' AND o.row_key=jsonb_build_array(requested.todo_id)
      ), visible AS MATERIALIZED (
        SELECT c.* FROM candidates c
        JOIN graph_readable_roots(ARRAY(SELECT node_id FROM candidates)) v USING(node_id)
      )
      SELECT t.todo_id,e.basis_id AS assignment_id,e.basis_version AS assignment_version,
        CASE WHEN n.kind='principal' THEN 'user' ELSE n.kind END AS assignee_kind,
        origin.row_key->>0 AS assignee_ref,c.display_name AS assignee_name
      FROM visible t LEFT JOIN LATERAL (
        SELECT e.basis_id,e.basis_version,e.object_id FROM graph_readable_binary e
        WHERE e.subject_id=t.node_id AND e.predicate='ASSIGNED_TO' OFFSET 0
      ) e ON true
      LEFT JOIN graph_nodes n ON n.node_id=e.object_id
      LEFT JOIN graph_node_origins origin ON origin.node_id=n.node_id AND origin.relation IN ('contacts','messaging_identities')
      LEFT JOIN contacts c ON n.kind='contact' AND c.contact_id=origin.row_key->>0""",
        (ids,),
    )
    return {r["todo_id"]: dict(r) for r in cur.fetchall()}


def detail_evidence(cur, owner, todo_id):
    task_node = native_node(cur, "todos", todo_id)
    if task_node is None:
        return []
    cur.execute(
        """SELECT action.action,action.recorded_at,
                  coalesce((SELECT jsonb_agg(c.passage ORDER BY c.ordinal)
                    FROM graph_record_citations c
                    WHERE c.record_id=action.action_id AND c.path='evidence.source_id'),'[]'::jsonb) AS evidence
           FROM (
               SELECT a.action_id,a.action,a.recorded_at
               FROM graph_structure e JOIN graph_task_actions a ON a.action_id=e.basis_id
               JOIN graph_nodes n ON n.node_id=a.action_id JOIN graph_scopes s USING(scope_id)
               WHERE e.object_id=%s AND e.predicate='ACTION_ON' AND s.owner_email=%s
                 AND graph_can_read_nodes(ARRAY[a.action_id])
               ORDER BY a.recorded_at DESC LIMIT 10
           ) action
           ORDER BY action.recorded_at DESC""",
        (task_node, owner),
    )
    return [dict(row) for row in cur.fetchall() if evidence_visible(cur, owner, row["evidence"])]


def accept_proposal(cur, owner, row, todo_id, *, assignee_confirmed=False):
    """Called under the proposal lock after the controller's current-source checks."""
    f = row["payload"]
    create = row["kind"] == "task"
    kind, ref = f.get("assignee_kind"), f.get("assignee_ref")
    proof = row["evidence"]
    if not proof:
        raise TaskConflict("source_changed")
    scope, digest, task, node, prior = begin(
        cur, owner, todo_id, "task_proposal", row["proposal_id"], [todo_id, f, proof]
    )
    if prior:
        return
    for item in proof:
        source = native_node(cur, "intelligence_sources", str(item["source_id"]))
        if source is None or not readable(cur, [source]):
            raise TaskConflict("source_changed")
    if create and task:
        raise TaskConflict("task_changed")
    if not create and (
        not task
        or task["status"] != f.get("target_status", "pending")
        or task["updated_at"] != _datetime(f.get("target_updated_at"))
    ):
        raise TaskConflict("task_changed")
    target = target_node(cur, scope, kind, ref)
    expected = None
    if not create:
        cur.execute(
            """SELECT basis_id,basis_version,object_id FROM graph_edges
              WHERE subject_id=%s AND predicate='ASSIGNED_TO'""",
            (node,),
        )
        current = cur.fetchone()
        if not current:
            raise TaskConflict("assignee_unavailable")
        expected = (current["basis_id"], current["basis_version"])
    if (create or current["object_id"] != target) and not assignee_confirmed:
        basis = "owner_task" if kind == "user" else "tracked_dependency"
        reviewed = f.get("review_evidence")
        if (
            not row.get("work_reviewed_at")
            or f.get("work_basis") != basis
            or not reviewed
            or any(e not in proof for e in reviewed)
        ):
            raise TaskConflict("assignee_requires_review")
    if create:
        cur.execute(
            """INSERT INTO todos(todo_id,description,status,due_date,analysis_owner) VALUES(%s,%s,'pending',%s,%s)""",
            (
                todo_id,
                f["statement"],
                f.get("due_date"),
                owner,
            ),
        )
        node = new_task(cur, todo_id, scope)
    else:
        cur.execute(
            """UPDATE todos SET description=%s,due_date=%s,
            status=%s,updated_at=clock_timestamp() WHERE todo_id=%s""",
            (
                f["statement"],
                f.get("due_date"),
                f.get("requested_status", "pending"),
                todo_id,
            ),
        )
    if f.get("project_id"):
        from projects import set_link

        set_link(cur, owner, f["project_id"], "task", todo_id, add=True)
    result = assign(cur, node, target, expected, "proposal", proof)
    cur.execute(
        "SELECT graph_add_task_action(%s,%s,%s)",
        (todo_id, "created" if create else "changed", Jsonb(proof)),
    )
    finish(cur, scope, "task_proposal", row["proposal_id"], digest, node, result)


def _datetime(value):
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) else None


def evidence_visible(cur, owner, evidence):
    """Saved quotes are protected even when the native task itself is visible."""
    from intelligence import _current

    if not evidence:
        return False
    for item in evidence:
        if not isinstance(item, dict) or not item.get("source_id"):
            return False
        source = native_node(cur, "intelligence_sources", str(item["source_id"]))
        if source is None or not readable(cur, [source]):
            return False
        cur.execute(
            """SELECT * FROM intelligence_sources WHERE source_id=%s
               AND (owner_email=%s OR owner_email IS NULL)""",
            (item["source_id"], owner),
        )
        row = cur.fetchone()
        if not row or row["payload"].get("deleted") or not _current(cur, row, owner, lock=False):
            return False
    return True


def replay_authorized(cur, owner, row):
    bind(cur, owner)
    if not evidence_visible(cur, owner, row["evidence"]):
        return False
    cur.execute(
        """SELECT r.subject_id,r.assertion_id AS assignment_id FROM graph_write_receipts r JOIN graph_scopes s
                   ON s.scope_id=r.actor_scope WHERE s.owner_email=%s AND operation='task_proposal' AND request_key=%s""",
        (owner, row["proposal_id"]),
    )
    receipt = cur.fetchone()
    if receipt:
        return readable(cur, [receipt["subject_id"], receipt["assignment_id"]])
    # Proposals accepted before cutover have no graph write receipt.
    node = native_node(cur, "todos", row["accepted_id"])
    return bool(node and readable(cur, [node]))
