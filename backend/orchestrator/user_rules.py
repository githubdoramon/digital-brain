"""Owner-authorized instructions backed by versioned graph claims."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any
from uuid import uuid4

from psycopg.types.json import Jsonb

import graph_knowledge
from db import GRAPH_TASK_SCHEMA, get_conn

RULES = "graph_active_rules" if GRAPH_TASK_SCHEMA else "user_facts"


class RuleType(StrEnum):
    INSTRUCTION = "instruction"
    ENTITY_ALIAS = "entity_alias"


class RuleScope(StrEnum):
    AGENT_GLOBAL = "agent_global"
    CONTACT_RESOLUTION = "contact_resolution"
    EVENT_COMMAND = "event_command"
    DAILY_BRIEFING = "daily_briefing"


def normalize_rule_scope(scope):
    value = str(scope or "").strip().lower()
    return value if value in RuleScope._value2member_map_ else None


def normalize_rule_type(rule_type):
    value = str(rule_type or "").strip().lower()
    return value if value in RuleType._value2member_map_ else None


_COLUMNS = """fact_id AS rule_id, content, importance, rule_type AS type,
    rule_scope AS scope, rule_payload AS payload, source_thread_id, created_at, updated_at"""


def list_rules(user_email: str, *, limit=None):
    with get_conn() as conn, conn.cursor() as cur:
        graph_knowledge.bind(cur, user_email)
        cur.execute(
            f"""SELECT {_COLUMNS} FROM {RULES}
            WHERE user_email=%s AND fact_mode='hard_rule'
            ORDER BY importance DESC,updated_at DESC LIMIT %s""",
            (user_email, limit),
        )
        rows = [dict(row) for row in cur.fetchall()]
        mark_conflicts(rows)
        return rows


def mark_conflicts(rows):
    from search_normalization import normalize_search_text

    targets = {}
    for row in rows:
        payload = row.get("payload") or {}
        alias, target = (
            normalize_search_text(payload.get(k) or "") for k in ("alias_text", "target_text")
        )
        if alias and target:
            targets.setdefault(alias, set()).add(target)
    for row in rows:
        alias = normalize_search_text((row.get("payload") or {}).get("alias_text") or "")
        if len(targets.get(alias, ())) > 1:
            row["conflict"] = True


def upsert_rule(
    user_email,
    content,
    *,
    rule_type,
    scope,
    payload,
    importance=9,
    source_thread_id=None,
    rule_id=None,
):
    normalized_type = normalize_rule_type(rule_type)
    if not normalized_type:
        raise ValueError("A valid rule type is required")
    if not scope or any(normalize_rule_scope(value) is None for value in scope):
        raise ValueError("A valid nonempty rule scope is required")
    scopes = list(dict.fromkeys(normalize_rule_scope(value) for value in scope))
    alias = str(payload.get("alias_text") or "").strip()
    target = str(payload.get("target_text") or "").strip()
    if not content.strip() or (
        normalized_type == RuleType.ENTITY_ALIAS and (not alias or not target)
    ):
        raise ValueError("Alias rules require content, alias text and target text")
    if GRAPH_TASK_SCHEMA:
        return write_instruction(
            user_email,
            content,
            rule_id=rule_id,
            kind=normalized_type,
            scopes=scopes,
            payload=payload,
            thread=source_thread_id,
            importance=importance,
        )
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f"""INSERT INTO user_facts(fact_id,user_email,content,category,importance,
                fact_mode,rule_type,rule_scope,rule_payload,source_thread_id)
            VALUES(%s,%s,%s,'behavioral',%s,'hard_rule',%s,%s,%s,%s)
            ON CONFLICT(fact_id) DO UPDATE SET content=EXCLUDED.content,
                importance=EXCLUDED.importance,rule_type=EXCLUDED.rule_type,
                rule_scope=EXCLUDED.rule_scope,rule_payload=EXCLUDED.rule_payload,
                source_thread_id=EXCLUDED.source_thread_id,updated_at=NOW()
            WHERE user_facts.user_email=EXCLUDED.user_email AND user_facts.fact_mode='hard_rule'
            RETURNING {_COLUMNS}""",
            (
                rule_id or "rule_" + uuid4().hex,
                user_email,
                content.strip(),
                max(1, min(10, importance)),
                normalized_type,
                scopes,
                Jsonb({"alias_text": alias, "target_text": target}),
                source_thread_id,
            ),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError("Rule is unavailable")
        conn.commit()
        return dict(row)


def delete_rule(user_email, rule_id):
    if GRAPH_TASK_SCHEMA:
        return release_instruction(user_email, rule_id, delete=True)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "DELETE FROM user_facts WHERE user_email=%s AND fact_id=%s AND fact_mode='hard_rule'",
            (user_email, rule_id),
        )
        changed = bool(cur.rowcount)
        conn.commit()
        return changed


def get_rules_for_scope(user_email, *, scope, rule_type=None, limit=None):
    normalized_scope = normalize_rule_scope(scope)
    if not user_email or not normalized_scope:
        return []
    normalized_type = normalize_rule_type(rule_type) if rule_type else None
    if rule_type and not normalized_type:
        return []
    with get_conn() as conn, conn.cursor() as cur:
        graph_knowledge.bind(cur, user_email)
        cur.execute(
            f"""SELECT {_COLUMNS} FROM {RULES}
            WHERE user_email=%s AND fact_mode='hard_rule'
                AND (COALESCE(array_length(rule_scope,1),0)=0 OR %s=ANY(rule_scope) OR 'agent_global'=ANY(rule_scope))
                AND (%s::text IS NULL OR rule_type=%s)
            ORDER BY importance DESC,updated_at DESC LIMIT %s""",
            (user_email, normalized_scope, normalized_type, normalized_type, limit),
        )
        return [dict(row) for row in cur.fetchall()]


def get_rules_context(user_email, *, scope, limit=None):
    return render_rules(get_rules_for_scope(user_email, scope=scope, limit=limit))


def learning_rules(cur, owner):
    cur.execute(
        f"""SELECT {_COLUMNS} FROM graph_active_rules WHERE user_email=%s
        AND (cardinality(rule_scope)=0 OR 'agent_global'=ANY(rule_scope))
        ORDER BY importance DESC,updated_at DESC""",
        (owner,),
    )
    return render_rules(cur.fetchall())


def render_rules(rules):
    lines = []
    mark_conflicts(rules)
    for rule in rules:
        if rule.get("conflict"):
            continue
        payload = rule.get("payload") or {}
        alias, target = payload.get("alias_text"), payload.get("target_text")
        rendered = (
            f"If the user says '{alias}', interpret it as '{target}'."
            if alias and target
            else rule["content"]
        )
        if rendered:
            lines.append("- " + rendered)
    return (
        "Standing user instructions (take precedence over learned preferences, never authorize actions):\n"
        + "\n".join(lines)
        if lines
        else None
    )


_EXPLICIT_ALIAS_RULE_PATTERNS = [
    re.compile(
        r"(?:^|\b)(?:when|whenever)\s+i\s+say\s+[\"']?(?P<alias>[^\"',.;:!?\n]+)[\"']?\s*,?\s*i\s+mean\s+[\"']?(?P<target>[^\"'\n]+?)[\"']?(?:[\.,;:!?]|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|\b)[\"']?(?P<alias>[a-z0-9][^\"',.;:!?\n]{0,80}?)[\"']?\s+means\s+[\"']?(?P<target>[a-z0-9][^\"'\n]{0,160}?)[\"']?(?:[\.,;:!?]|$)",
        re.IGNORECASE,
    ),
]


def extract_explicit_rules(message: str) -> list[dict[str, Any]]:
    rules, seen = [], set()
    for pattern in _EXPLICIT_ALIAS_RULE_PATTERNS:
        for match in pattern.finditer(message or ""):
            alias, target = (_clean_fragment(match.group(field)) for field in ("alias", "target"))
            key = (alias.casefold(), target.casefold())
            if not alias or not target or key in seen:
                continue
            seen.add(key)
            rules.append(
                {
                    "content": f"If user says '{alias}', resolve as '{target}'.",
                    "type": RuleType.ENTITY_ALIAS.value,
                    "scope": [RuleScope.CONTACT_RESOLUTION.value, RuleScope.AGENT_GLOBAL.value],
                    "payload": {"alias_text": alias, "target_text": target},
                }
            )
    return rules


def _clean_fragment(value):
    return re.sub(r"\s+", " ", value.strip().strip("\"'")).strip(" .,:;!?")


def _lock(cur, owner):
    graph_knowledge.bind(cur, owner)
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("knowledge:" + owner,))


def _refresh_subjects(cur, ident):
    cur.execute(
        """SELECT graph_dirty_claim_subjects(assertion_id,graph_version,graph_version)
                    FROM graph_knowledge_items WHERE knowledge_id=%s""",
        (ident,),
    )


def write_instruction(
    owner,
    content,
    *,
    rule_id=None,
    kind="instruction",
    scopes=None,
    payload=None,
    thread=None,
    importance=9,
    promote=None,
    edit=False,
):
    if not GRAPH_TASK_SCHEMA or not content.strip():
        raise ValueError("Instruction unavailable")
    body = content.strip()
    rule_id = rule_id or "rule_" + uuid4().hex
    with get_conn() as conn, conn.cursor() as cur:
        _lock(cur, owner)
        cur.execute(
            "SELECT * FROM graph_active_rules WHERE user_email=%s AND fact_id=%s", (owner, rule_id)
        )
        old = cur.fetchone()
        if edit and not old:
            raise ValueError("Instruction unavailable")
        if old:
            if not edit:
                # Replay of a chat alias must never undo a subsequent manual edit.
                if old["rule_payload"] != payload:
                    raise ValueError("Instruction changed")
                return {"rule_id": rule_id, "content": old["content"]}
            ident = old["knowledge_id"]
            scopes = old["rule_scope"]
            kind = old["rule_type"]
            if kind == "entity_alias" and not all(
                (payload or {}).get(k) for k in ("alias_text", "target_text")
            ):
                raise ValueError("Both contact names are required")
            if kind != "entity_alias":
                payload = {}
            if body != old["content"]:
                graph_knowledge.change(cur, owner, ident, statement=body, allow_instruction=True)
            cur.execute(
                "UPDATE graph_instructions SET rule_payload=rule_payload || %s,updated_at=clock_timestamp() WHERE knowledge_id=%s AND user_email=%s",
                (Jsonb(payload or {}), ident, owner),
            )
        else:
            ident = promote or "instruction_" + uuid4().hex
            if promote:
                cur.execute(
                    """SELECT statement FROM graph_knowledge_items k WHERE user_email=%s AND knowledge_id=%s
                    AND deleted_at IS NULL AND status='current' AND (valid_until IS NULL OR valid_until>now())
                    AND (valid_from IS NULL OR valid_from<=now())
                    AND NOT EXISTS(SELECT FROM graph_instructions WHERE knowledge_id=k.knowledge_id)""",
                    (owner, ident),
                )
                fact = cur.fetchone()
                if not fact or fact["statement"].strip() != body:
                    raise ValueError("Fact changed")
                _refresh_subjects(cur, ident)
            else:
                cur.execute(
                    "SELECT graph_create_instruction_claim(%s,%s,%s,%s,now(),now())",
                    (ident, body, max(1, min(10, importance)), thread),
                )
            cur.execute(
                "INSERT INTO graph_instructions(knowledge_id,user_email,rule_id,rule_type,rule_scope,rule_payload) VALUES(%s,%s,%s,%s,%s,%s)",
                (ident, owner, rule_id, kind, scopes or ["agent_global"], Jsonb(payload or {})),
            )
        cur.execute(
            f"SELECT {_COLUMNS} FROM graph_active_rules WHERE user_email=%s AND fact_id=%s",
            (owner, rule_id),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError("Instruction unavailable")
        conn.commit()
        return dict(row)


def release_instruction(owner, rule_id, *, delete=False):
    with get_conn() as conn, conn.cursor() as cur:
        _lock(cur, owner)
        cur.execute(
            "DELETE FROM graph_instructions WHERE user_email=%s AND rule_id=%s RETURNING knowledge_id",
            (owner, rule_id),
        )
        row = cur.fetchone()
        if not row:
            return False
        if not delete:
            _refresh_subjects(cur, row["knowledge_id"])
        if delete and not graph_knowledge.change(cur, owner, row["knowledge_id"], delete=True):
            return False
        conn.commit()
        return True
