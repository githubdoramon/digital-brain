"""Typed knowledge references wrap opaque IDs; existing stored links stay stable."""

from __future__ import annotations


def contact_ref(contact_id):
    # An opaque contact ID may itself start with contact:. Do not strip it.
    return "contact:" + contact_id


def resolve_contact_ref(value, contacts, *, known_refs=()):
    canonical = {contact_ref(c["contact_id"]) for c in contacts} | set(known_refs)
    if value in canonical:
        return value
    # Accept only an exact supplied opaque ID, never a label or a guessed suffix.
    aliases = {contact_ref(c["contact_id"]) for c in contacts if c["contact_id"] == value}
    return (
        next(iter(aliases))
        if isinstance(value, str) and value.startswith("contact:") and len(aliases) == 1
        else value
    )


def normalize_finding(finding, context):
    contacts = context.get("contacts", [])
    known_refs = {entity["entity_ref"] for entity in context.get("entities", [])}

    def resolve(value):
        return resolve_contact_ref(value, contacts, known_refs=known_refs)

    result = {
        **finding,
        "subject_ref": resolve(finding.get("subject_ref")),
    }
    if "related_subjects" in finding:
        result["related_subjects"] = list(
            dict.fromkeys(resolve(ref) for ref in finding["related_subjects"])
        )
    if finding.get("assignee_kind") == "contact":
        value = finding.get("assignee_ref")
        ids = {c["contact_id"] for c in contacts}
        # Assignees store opaque IDs, whereas subject/person refs are typed.
        if value not in ids:
            matches = {c["contact_id"] for c in contacts if contact_ref(c["contact_id"]) == value}
            if len(matches) == 1:
                result["assignee_ref"] = next(iter(matches))
    if finding.get("assignee_kind") in {"identity", "contact"} and finding.get("kind") in {
        "task",
        "task_change",
        "complete",
    }:
        value = result.get("assignee_ref")
        known_contacts = {c["contact_id"] for c in contacts}
        if value and not (result["assignee_kind"] == "contact" and value in known_contacts):
            people = context.get("people", [])
            matches = [p for p in people if p["identity_id"] == value]
            if not matches:
                matches = [p for p in people if "identity:" + p["identity_id"] == value]
            if len(matches) == 1:
                person = matches[0]
                if person.get("is_self"):
                    result.update(assignee_kind="user", assignee_ref=None)
                elif (
                    result["assignee_kind"] == "contact"
                    and person.get("contact_id") in known_contacts
                ):
                    result["assignee_ref"] = person["contact_id"]
                else:
                    result.update(assignee_kind="identity", assignee_ref=person["identity_id"])
    if isinstance(graph := finding.get("contact_changes"), dict):
        result["contact_changes"] = {
            **graph,
            "people": [{**p, "ref": resolve(p["ref"])} for p in graph.get("people", [])],
            "relationships": [
                {**r, "from_ref": resolve(r["from_ref"]), "to_ref": resolve(r["to_ref"])}
                for r in graph.get("relationships", [])
            ],
        }
    return result
