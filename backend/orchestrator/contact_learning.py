"""Evidence-backed contact graph changes shared by every learning entry point.

The extractor describes one connected change. The controller owns identity checks,
replay receipts, automatic application and the review path, in one transaction.
"""

from __future__ import annotations

import re

from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

import graph_contacts
import graph_projects
from birthdays import birthday_label, birthday_parts, birthday_value, parse_birthday
from knowledge_references import contact_ref, normalize_finding
from learning_validation import reject
from search_normalization import normalize_search_text


class PersonChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str = Field(pattern=r"^(contact:.+|new:[a-z0-9_.-]{1,80})$")
    display_name: str = Field(min_length=1, max_length=200)
    birthday: str | None = None

    @field_validator("birthday")
    @classmethod
    def valid_birthday(cls, value):
        parsed = parse_birthday(value)
        return parsed.isoformat() if hasattr(parsed, "isoformat") else parsed


class RelationshipChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    from_ref: str
    to_ref: str
    relationship_type: str = Field(min_length=1, max_length=80)
    reciprocal_type: str = Field(min_length=1, max_length=80)


class ContactChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")
    people: list[PersonChange] = Field(min_length=1, max_length=10)
    relationships: list[RelationshipChange] = Field(default_factory=list, max_length=10)


def _name(value):
    return " ".join(value.casefold().split())


def validate(finding, context, evidence):
    import knowledge

    finding = normalize_finding(finding, context)
    try:
        graph = ContactChanges.model_validate(finding.get("contact_changes")).model_dump()
    except ValidationError as exc:
        reject("invalid_contact_change", "invalid_contact_schema",
               errors=exc.errors(include_input=False, include_context=False))
    if finding.get("inferred") and not finding.get("inference_reason"):
        reject("invalid_contact_change", "missing_inference_reason")
    known = {contact_ref(c["contact_id"]): c for c in context.get("contacts", [])}
    refs = {p["ref"] for p in graph["people"]}
    if len(refs) != len(graph["people"]):
        reject("invalid_contact_change", "duplicate_person_refs")
    quotes = " ".join(e["quote"] for e in evidence)
    confirmed, anchored_contacts = [], []
    for person in graph["people"]:
        ref = person["ref"]
        if ref.startswith("contact:"):
            if ref not in known:
                reject("invalid_contact_change", "unknown_contact_ref", person_ref=ref)
            person["display_name"] = known[ref]["display_name"]
            anchored = any(
                r.get("payload", {}).get("contact_id") == known[ref]["contact_id"]
                or known[ref]["contact_id"] in r.get("payload", {}).get("confirmed_contact_ids", [])
                for r in context.get("source_context", [])
            ) or any(
                p.get("contact_id") == known[ref]["contact_id"]
                and any(
                    r.get("payload", {}).get("identity_id") == p["identity_id"]
                    for r in context.get("source_context", [])
                )
                for p in context.get("people", [])
            )
            names = [known[ref]["display_name"], *(known[ref].get("aliases") or [])]
            full_name = any(len(n.split()) > 1 and _name(n) in _name(quotes) for n in names)
            if (anchored or full_name) and not knowledge.ambiguous_contact(
                {"subject_ref": ref}, context, evidence
            ):
                confirmed.append(ref)
            if anchored:
                anchored_contacts.append(ref)
        elif not re.search(r"(?<!\w)" + re.escape(person["display_name"]) + r"(?!\w)", quotes):
            reject("invalid_contact_change", "new_person_name_not_in_evidence", person_ref=ref,
                   suggested_name=person["display_name"])
        if person.get("birthday") and not person["birthday"].startswith("--"):
            if not re.search(r"\b" + person["birthday"][:4] + r"\b", quotes):
                reject("invalid_contact_change", "birth_year_not_in_evidence")
    for rel in graph["relationships"]:
        if (
            rel["from_ref"] not in refs
            or rel["to_ref"] not in refs
            or rel["from_ref"] == rel["to_ref"]
        ):
            reject("invalid_contact_change", "invalid_relationship_endpoints")
        rel["relationship_type"] = rel["relationship_type"].strip().title()
        rel["reciprocal_type"] = rel["reciprocal_type"].strip().title()
        if not rel["relationship_type"] or not rel["reciprocal_type"]:
            reject("invalid_contact_change", "empty_relationship_type")
    return {
        **finding,
        "subject_ref": "general",
        "assignee_kind": "user",
        "assignee_ref": None,
        "existing_id": None,
        "project_id": None,
        "due_date": None,
        "valid_from": None,
        "valid_until": None,
        "contact_changes": graph,
        "confirmed_contacts": confirmed,
        "anchored_contacts": anchored_contacts,
    }


def _dedupe(finding):
    import intelligence

    graph = finding["contact_changes"]
    people = {p["ref"]: p for p in graph["people"]}

    def person_key(ref):
        if ref.startswith("contact:"):
            return ref
        anchors = []
        for r in graph["relationships"]:
            if r["from_ref"] == ref and r["to_ref"].startswith("contact:"):
                anchors.append((r["to_ref"], r["relationship_type"], r["reciprocal_type"]))
            if r["to_ref"] == ref and r["from_ref"].startswith("contact:"):
                anchors.append((r["from_ref"], r["reciprocal_type"], r["relationship_type"]))
        return intelligence.key(_name(people[ref]["display_name"]), sorted(anchors))

    names = {ref: person_key(ref) for ref in people}
    return intelligence.key(
        "contact_change",
        sorted((names[p["ref"]], p.get("birthday") or "") for p in people.values()),
        sorted(
            graph_contacts.edge_key(names[r["from_ref"]], names[r["to_ref"]], r["relationship_type"], r["reciprocal_type"])
            for r in graph["relationships"]
        ),
    )


def _edges(cur, ids, *, lock=True):
    if lock and graph_contacts.enabled():
        cur.execute("SELECT contact_id FROM contacts WHERE contact_id=ANY(%s) ORDER BY contact_id FOR UPDATE",(ids,))
    row_lock="" if not lock or graph_contacts.enabled() else " FOR UPDATE"
    cur.execute(
        f"""SELECT relationship_id,from_contact_id,to_contact_id,relationship_type,reciprocal_type
        FROM {graph_contacts.RELATIONSHIPS} WHERE from_contact_id=ANY(%s) AND to_contact_id=ANY(%s)
        ORDER BY relationship_id{row_lock}""",
        (ids, ids),
    )
    return [dict(r) for r in cur.fetchall()]


def _pair(edge, source, target):
    if edge["from_contact_id"] == source and edge["to_contact_id"] == target:
        return edge["relationship_type"], edge.get("reciprocal_type")
    if edge["from_contact_id"] == target and edge["to_contact_id"] == source:
        return edge.get("reciprocal_type") or edge["relationship_type"], edge["relationship_type"]
    return None


def relationship_state(edges, resolved, rel):
    source, target = resolved[rel["from_ref"]], resolved[rel["to_ref"]]
    expected = graph_contacts.labels(rel["relationship_type"], rel["reciprocal_type"])
    current = []
    for edge in edges:
        pair = _pair(edge, source, target)
        if pair:
            current.append(pair)
            if graph_contacts.labels(*pair) == expected:
                return current, edge
    return current, None


def birthday_changes(old, new):
    return bool(new and new != old and not (old and new.startswith("--") and old.endswith(new[1:])))


def _exact_contacts(contacts, name):
    """Count people, not spellings. A shared full-name alias is ambiguous too."""
    normalized = normalize_search_text(name)
    return {
        ident for ident, contact in contacts.items()
        if any(normalize_search_text(value) == normalized for value in
               (contact["display_name"], *(contact.get("aliases") or [])) if value)
    }


def _short_name_matches(saved_name, source_name):
    """Match an ordered shortened name only inside an existing relationship."""
    saved = normalize_search_text(saved_name).split()
    source = normalize_search_text(source_name).split()
    if not 2 <= len(saved) < len(source) or saved[0] != source[0]:
        return False
    remaining = iter(source[1:])
    return all(token in remaining for token in saved[1:])


def _saved_pair_matches(graph, people, contacts, edges, exact, resolutions):
    """Resolve both ends only when the quoted name and saved edge identify one pair."""
    matches = {ref: set() for ref in people}
    for rel in graph["relationships"]:
        refs = rel["from_ref"], rel["to_ref"]
        if refs[0].startswith("new:") == refs[1].startswith("new:") or any(ref in resolutions for ref in refs):
            continue
        new_ref, typed_ref = refs if refs[0].startswith("new:") else refs[::-1]
        name = people[new_ref]["display_name"]
        typed_name = people[typed_ref]["display_name"]
        typed_id = typed_ref.removeprefix("contact:")
        if min(len(name.split()), len(typed_name.split())) < 2 or exact[typed_ref] != {typed_id}:
            continue
        relatives = exact[new_ref] or {
            ident for ident, contact in contacts.items()
            if any(_short_name_matches(value, name) for value in
                   (contact["display_name"], *(contact.get("aliases") or [])) if value)
        }
        typed_first = normalize_search_text(typed_name).split()[0]
        typed_candidates = {
            ident for ident, contact in contacts.items()
            if normalize_search_text(contact["display_name"]).split()[:1] == [typed_first]
        }
        expected = graph_contacts.labels(rel["relationship_type"], rel["reciprocal_type"])
        pairs = set()
        for edge in edges:
            left, right = edge["from_contact_id"], edge["to_contact_id"]
            for source, target in ((left, right), (right, left)):
                new_id, existing_id = (source, target) if refs[0] == new_ref else (target, source)
                if new_id in relatives and existing_id in typed_candidates:
                    if graph_contacts.labels(*_pair(edge, source, target)) == expected:
                        pairs.add((new_id, existing_id))
        if len(pairs) == 1:
            new_id, existing_id = next(iter(pairs))
            if existing_id == typed_id and len(exact[new_ref]) <= 1:
                matches[new_ref].add(new_id)
                matches[typed_ref].add(typed_id)
    return {ref: next(iter(ids)) for ref, ids in matches.items() if len(ids) == 1}


def _candidates(cur, ids, first_names, *, lock):
    # A truncated search cannot prove uniqueness. Review pages share one read.
    suffix = "FOR UPDATE" if lock else ""
    cur.execute(
        f"""SELECT contact_id,display_name,aliases,birthday,birthday_month,birthday_day
        FROM contacts WHERE contact_id=ANY(%s) OR lower(split_part(trim(display_name),' ',1))=ANY(%s)
            OR EXISTS(SELECT 1 FROM unnest(aliases) a WHERE lower(split_part(trim(a),' ',1))=ANY(%s))
        ORDER BY (contact_id=ANY(%s)) DESC,contact_id LIMIT 200 {suffix}""",
        (ids, first_names, first_names, ids),
    )
    return {r["contact_id"]: dict(r) for r in cur.fetchall()}


def _refresh_name_choices(cur, rows):
    """Recheck old questions without rewriting the stored approval snapshot."""
    pending = [
        row["payload"] for row in rows if row["kind"] == "contact_change"
        and any(len(c["display_name"].split()) > 1
                for c in row["payload"].get("contact_plan", {}).get("choices", []))
    ]
    if not pending:
        return
    people = [person for payload in pending for person in payload["contact_changes"]["people"]]
    ids = {p["ref"].removeprefix("contact:") for p in people if p["ref"].startswith("contact:")}
    first_names = {_name(p["display_name"]).split()[0] for p in people}
    contacts = _candidates(cur, sorted(ids), sorted(first_names), lock=False)
    if len(contacts) == 200:
        return
    edges = _edges(cur, list(contacts), lock=False)
    for payload in pending:
        plan = payload["contact_plan"]
        try:
            reviewed = _plan(cur, None, payload, candidates=(contacts, edges))
        except ValueError:
            continue
        remaining = {choice["ref"] for choice in reviewed["choices"]}
        for choice in list(plan["choices"]):
            ref = choice["ref"]
            ident = reviewed["resolved"][ref]
            if (ref not in remaining
                    and len(choice["display_name"].split()) > 1
                    and ident in {c["contact_id"] for c in choice["candidates"]}):
                plan["resolved"][ref] = ident
                plan["choices"].remove(choice)
        if not plan["choices"]:
            plan["review_reasons"] = reviewed["review_reasons"]


def visible_reviews(cur, rows):
    """Compare pending contact cards with live values in batched reads."""
    _refresh_name_choices(cur, rows)
    plans = [
        row["payload"]["contact_plan"] for row in rows
        if row["kind"] == "contact_change" and row["payload"].get("contact_plan")
    ]
    if not plans:
        return rows
    # The graph projection encodes not-yet-created contacts as null.
    ids = sorted({ident for plan in plans for ident in plan["resolved"].values() if ident})
    cur.execute("SELECT contact_id,birthday,birthday_month,birthday_day FROM contacts WHERE contact_id=ANY(%s)", (ids,))
    birthdays = {r["contact_id"]: birthday_value(r) for r in cur.fetchall()}
    edges = _edges(cur, ids, lock=False)
    visible = []
    for row in rows:
        if row["kind"] != "contact_change" or not row["payload"].get("contact_plan"):
            visible.append(row)
            continue
        payload = row["payload"]
        plan, graph = payload["contact_plan"], payload["contact_changes"]
        resolved = plan["resolved"]
        if plan["choices"]:
            visible.append(row)
            continue
        changes = []
        for person in graph["people"]:
            ref = person["ref"]
            ident = resolved[ref]
            if ident not in birthdays:
                changes.append({"kind": "create", "ref": ref})
            old = birthdays.get(ident)
            if birthday_changes(old, person.get("birthday")):
                changes.append({"kind": "birthday", "ref": ref, "before": old})
        for index, rel in enumerate(graph["relationships"]):
            current, match = relationship_state(edges, resolved, rel)
            if not match:
                changes.append({"kind": "relationship", "index": index, "before": current[0] if current else None})
        if changes:
            plan["changes"] = changes
            visible.append(row)
    return visible


def _plan(cur, owner, finding, resolutions=None, *, candidates=None):
    if candidates is None and graph_contacts.enabled():
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)",(owner,))
    import intelligence

    graph = finding["contact_changes"]
    resolutions = resolutions or {}
    people = {p["ref"]: p for p in graph["people"]}
    if any(ref not in people for ref in resolutions):
        raise ValueError("invalid_contact_resolution")
    selected_ids = [v for v in resolutions.values() if v != "create"]
    ids = [r.removeprefix("contact:") for r in people if r.startswith("contact:")]
    first_names = list({_name(p["display_name"]).split()[0] for p in people.values()})
    if candidates is None:
        contacts = _candidates(cur, ids + selected_ids, first_names, lock=True)
        edges = _edges(cur, list(contacts))
    else:
        contacts, edges = candidates
    exact = {ref: _exact_contacts(contacts, person["display_name"]) for ref, person in people.items()}
    saved_pairs = (
        _saved_pair_matches(graph, people, contacts, edges, exact, resolutions)
        if len(contacts) < 200 else {}
    )
    strong_existing = {
        ref for ref in people
        if ref in finding.get("anchored_contacts", [])
        or (ref in finding["confirmed_contacts"] and len(contacts) < 200
            and exact[ref] == {ref.removeprefix("contact:")})
    }
    # New refs have source-quoted names. Existing refs carry the saved display
    # name even when only a first name was spoken, so still require evidence.
    by_name = {
        ref: next(iter(exact[ref])) for ref, person in people.items()
        if ref.startswith("new:") and len(person["display_name"].split()) > 1
        and len(contacts) < 200 and len(exact[ref]) == 1
    }
    new_anchors = {
        ref
        for ref, person in people.items()
        if ref.startswith("new:")
        and len(person["display_name"].split()) > 1
        and not any(
            _name(c["display_name"]).split()[0] == _name(person["display_name"]).split()[0]
            for c in contacts.values()
        )
    }
    resolved, choices, reasons = {}, [], []
    has_changes = False
    if len(contacts) == 200:
        reasons.append("identity_uncertain")
    for ref, person in people.items():
        selection = resolutions.get(ref)
        original = ref.removeprefix("contact:") if ref.startswith("contact:") else None
        if original and original not in contacts:
            raise ValueError("contact_changed")
        matches = [
            c
            for c in contacts.values()
            if _name(c["display_name"]).split()[0] == _name(person["display_name"]).split()[0]
            or any(_name(a) == _name(person["display_name"]) for a in c.get("aliases") or [])
        ]
        if original and original not in {c["contact_id"] for c in matches}:
            matches.append(contacts[original])
        # A named child already linked to this exact parent is a stronger match than a name.
        related = set()
        for rel in graph["relationships"]:
            other = (
                rel["to_ref"]
                if rel["from_ref"] == ref
                else rel["from_ref"]
                if rel["to_ref"] == ref
                else ""
            )
            if not other.startswith("contact:") or (
                other not in strong_existing and other not in resolutions
            ):
                continue
            other_id = resolutions.get(other) or other.removeprefix("contact:")
            expected = (
                (rel["relationship_type"], rel["reciprocal_type"])
                if rel["from_ref"] == ref
                else (rel["reciprocal_type"], rel["relationship_type"])
            )
            related.update(
                c["contact_id"]
                for c in matches
                if any(
                    graph_contacts.labels(*pair) == graph_contacts.labels(*expected)
                    for e in edges if (pair := _pair(e, c["contact_id"], other_id))
                )
            )
        inferred = next(iter(related)) if len(related) == 1 else None
        if ref.startswith("new:") and len(person["display_name"].split()) > 1:
            # A matching relationship cannot override a different full name.
            inferred = by_name.get(ref)
            if related and inferred not in related:
                inferred = None
            inferred = inferred or saved_pairs.get(ref)
        if inferred and (inferred in ids or list(by_name.values()).count(inferred) > 1):
            inferred = None
        identity_clear = (
            ref in strong_existing or ref in saved_pairs or (original in related and len(related) == 1)
        )
        needs_choice = (original is not None and not identity_clear) or (
            original is None and bool(matches) and not inferred
        )
        if selection:
            if selection == "create":
                if original:
                    raise ValueError("invalid_contact_resolution")
            elif selection not in contacts:
                raise ValueError("invalid_contact_resolution")
            target = selection if selection != "create" else None
        else:
            target = original or inferred
        if needs_choice and not selection:
            choices.append(
                {
                    "ref": ref,
                    "display_name": person["display_name"],
                    "can_create": original is None,
                    "candidates": [
                        {"contact_id": c["contact_id"], "display_name": c["display_name"]}
                        for c in matches
                    ],
                }
            )
            reasons.append("identity_uncertain")
        if (
            not original
            and not target
            and len(person["display_name"].split()) < 2
            and not any(
                (r["from_ref"] == ref and r["to_ref"] in strong_existing | new_anchors)
                or (r["to_ref"] == ref and r["from_ref"] in strong_existing | new_anchors)
                for r in graph["relationships"]
            )
        ):
            reasons.append("identity_uncertain")
        resolved[ref] = (
            target
            or "learned_"
            + intelligence.key(owner, _name(person["display_name"]), _dedupe(finding))[:32]
        )
        old = birthday_value(contacts.get(resolved[ref], {}))
        new = person.get("birthday")
        has_changes |= resolved[ref] not in contacts or birthday_changes(old, new)
        compatible = (
            old
            and new
            and (
                old == new
                or (new.startswith("--") and old.endswith(new[1:]))
                or (old.startswith("--") and new.endswith(old[1:]))
            )
        )
        if old and new and not compatible:
            reasons.append("birthday_conflict")
    if len(set(resolved.values())) != len(resolved):
        raise ValueError("invalid_contact_resolution")
    for rel in graph["relationships"]:
        current, match = relationship_state(edges, resolved, rel)
        if not match:
            has_changes = True
            if current:
                reasons.append("relationship_conflict")
    if finding.get("confidence") != "high" or finding.get("status") != "current":
        reasons.append("evidence_uncertain")
    snapshot = {
        "birthdays": {c: birthday_value(row) for c, row in contacts.items()},
        "relationships": edges,
    }
    return {
        "resolved": resolved,
        "choices": choices,
        "review_reasons": sorted(set(reasons)),
        "snapshot": snapshot,
        "has_changes": has_changes,
    }


def _apply(cur, owner, finding, plan, *, wake_deferred=True):
    import contacts
    import intelligence
    from schemas import ContactRelationshipIn

    graph = finding["contact_changes"]
    mapping = plan["resolved"]
    for person in graph["people"]:
        ident = mapping[person["ref"]]
        cur.execute(
            "INSERT INTO contacts(contact_id,display_name) VALUES(%s,%s) ON CONFLICT DO NOTHING",
            (ident, person["display_name"]),
        )
        value = person.get("birthday")
        old = plan["snapshot"]["birthdays"].get(ident)
        if birthday_changes(old, value):
            cur.execute(
                "UPDATE contacts SET birthday=%s,birthday_month=%s,birthday_day=%s WHERE contact_id=%s",
                (*birthday_parts(value), ident),
            )
        if value:
            intelligence._save_knowledge(
                cur,
                owner,
                {
                    **finding,
                    "kind": "knowledge",
                    "subject_ref": contact_ref(ident),
                    "related_subjects": [],
                    "entities": [],
                    "existing_id": None,
                    "predicate": "birthday",
                    "category": "biographical",
                    "status": "current",
                    "statement": f"{person['display_name']}'s birthday is {birthday_label(value)}.",
                },
            )
    for rel in graph["relationships"]:
        source, target = mapping[rel["from_ref"]], mapping[rel["to_ref"]]
        _, match = relationship_state(plan["snapshot"]["relationships"], mapping, rel)
        existing = match or next(
            (e for e in plan["snapshot"]["relationships"] if _pair(e, source, target)), None
        )
        rel_id = (
            existing["relationship_id"]
            if existing
            else "rel_learned_" + intelligence.key(*( ([owner] if graph_contacts.enabled() else []) + sorted([source,target])))[:32]
        )
        # Keep the original direction, spelling and citations for a known link.
        if not match:
            contacts._upsert_contact_relationships(
                cur,
                source,
                [
                    ContactRelationshipIn(
                        relationship_id=rel_id,
                        from_contact_id=source,
                        to_contact_id=target,
                        relationship_type=rel["relationship_type"],
                        reciprocal_type=rel["reciprocal_type"],
                    )
                ],
                proof=finding.get("evidence",()),
            )
        names = {p["ref"]: p["display_name"] for p in graph["people"]}
        intelligence._save_knowledge(
            cur,
            owner,
            {
                **finding,
                "kind": "knowledge",
                "subject_ref": contact_ref(source),
                "related_subjects": [contact_ref(target)],
                "entities": [],
                "existing_id": None,
                "predicate": "relationship." + intelligence.key(*sorted([source, target]))[:24],
                "category": "biographical",
                "status": "current",
                "statement": f"{names[rel['from_ref']]} is {names[rel['to_ref']]}'s {rel['relationship_type'].lower()}.",
            },
        )
    if wake_deferred:
        cur.execute(
            """UPDATE knowledge_learning SET status='pending',attempts=0,next_attempt_at=NOW()
            WHERE user_email=%s AND source_id=ANY(%s) AND status='deferred'""",
            (owner, [e["source_id"] for e in finding["evidence"]]),
        )
    return mapping


def lock_changes(cur, owner):
    # Always acquire owner knowledge before the shared graph lock, including mixed batches.
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("knowledge:" + owner,))
    # Contacts are installation-shared, so simultaneous owners must not create duplicates.
    cur.execute("SELECT pg_advisory_xact_lock(732141980)")


def save(cur, owner, finding, *, replaces=None):
    import intelligence

    lock_changes(cur, owner)
    dedupe = _dedupe(finding)
    # The graph projection omits proposals when their evidence is superseded or
    # otherwise unreadable, but their owner-scoped deduplication receipt remains
    # authoritative. Check it before _apply: the projection's insert may conflict
    # even when its read found nothing, after contact changes already took place.
    cur.execute(
        """SELECT 1 FROM intelligence_proposals WHERE user_email=%s AND dedupe_key=%s
           AND NOT (proposal_id IS NOT DISTINCT FROM %s AND status='expired')""",
        (owner, dedupe, replaces),
    )
    if cur.fetchone():
        return None
    plan = _plan(cur, owner, finding)
    automatic = not replaces and not plan["review_reasons"]
    if automatic and graph_projects.enabled():
        from intelligence_reanalysis import has_pending_contact_review

        automatic = not has_pending_contact_review(cur, owner, finding["evidence"])
    if not automatic and not plan["has_changes"] and not plan["choices"]:
        return None
    payload = {**finding, "contact_plan": plan}
    result = (
        _apply(cur, owner, finding, plan, wake_deferred=plan["has_changes"]) if automatic else None
    )
    cur.execute(
        f"""INSERT INTO {graph_projects.PROPOSALS}(proposal_id,user_email,kind,dedupe_key,payload,evidence,reason,
            status,accepted_id,resolved_at,resolution_evidence)
        VALUES(%s,%s,'contact_change',%s,%s,%s,%s,%s,%s,CASE WHEN %s THEN NOW() END,%s)""",
        (
            intelligence.proposal_revision_id(cur, owner, dedupe, replaces),
            owner,
            dedupe,
            intelligence.json_value({k: v for k, v in payload.items() if k != "evidence"}),
            Jsonb(finding["evidence"]),
            finding.get("reason", ""),
            "accepted" if automatic else "pending",
            next(iter(result.values())) if result else None,
            automatic,
            Jsonb({"automatic": automatic, "contacts": result}),
        ),
    )
    return (
        ("contact_changes_applied" if plan["has_changes"] else "contact_changes_supported")
        if automatic
        else "proposals_created"
    )


def accept(cur, owner, row, resolutions=None):
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ("knowledge:" + owner,))
    cur.execute("SELECT pg_advisory_xact_lock(732141980)")
    finding = {**row["payload"], "evidence": row["evidence"]}
    allowed = {
        c["ref"]: {v["contact_id"] for v in c["candidates"]}
        | ({"create"} if c["can_create"] else set())
        for c in finding["contact_plan"]["choices"]
    }
    if any(
        ref not in allowed or value not in allowed[ref]
        for ref, value in (resolutions or {}).items()
    ):
        return {"accepted": False, "reason": "contact_resolution_required"}
    plan = _plan(cur, owner, finding, resolutions)
    if plan["choices"]:
        return {"accepted": False, "reason": "contact_resolution_required"}
    previous = finding["contact_plan"]["snapshot"]
    for ref, ident in plan["resolved"].items():
        if not ref.startswith("new:") or ref in (resolutions or {}):
            continue
        if ref in allowed:
            if ident not in allowed[ref]:
                return {"accepted": False, "reason": "contact_resolution_required"}
        elif finding["contact_plan"]["resolved"].get(ref) != ident and (
            ident in plan["snapshot"]["birthdays"]
            or finding["contact_plan"]["resolved"].get(ref) in previous["birthdays"]
        ):
            return {"accepted": False, "reason": "contact_changed"}
    for ident in plan["resolved"].values():
        if (
            ident in previous["birthdays"]
            and plan["snapshot"]["birthdays"].get(ident) != previous["birthdays"][ident]
        ):
            return {"accepted": False, "reason": "contact_changed"}

    def relevant(edges):
        return [
            e
            for e in edges
            if e["from_contact_id"] in plan["resolved"].values()
            and e["to_contact_id"] in plan["resolved"].values()
        ]

    if relevant(previous["relationships"]) != relevant(plan["snapshot"]["relationships"]):
        return {"accepted": False, "reason": "contact_changed"}
    result = _apply(cur, owner, finding, plan)
    cur.execute(
        f"UPDATE {graph_projects.PROPOSALS} SET status='accepted',accepted_id=%s,resolved_at=NOW(),resolution_evidence=%s WHERE proposal_id=%s",
        (
            next(iter(result.values())),
            Jsonb({"automatic": False, "contacts": result}),
            row["proposal_id"],
        ),
    )
    return {"accepted": True, "contacts": result}
