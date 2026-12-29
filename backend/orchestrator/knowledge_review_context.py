"""Model-facing identity evidence and bounded, content-free review diagnostics."""

import contact_names
from knowledge_references import contact_ref
from search_normalization import normalize_search_text

# These labels describe a model judgment. They are never inferred from source wording.
RESOLUTION = (
    "original_speaker",
    "owner_answer",
    "explicit_name",
    "naming_option",
    "clarification",
    "confirmed_link",
)
BLOCKERS = (
    "no_matching_person",
    "competing_people",
    "unclear_referent",
    "indirect_speech",
    "conflict",
    "missing_context",
)
BASIS = (*RESOLUTION, *BLOCKERS, "no_durable_fact")

GUIDANCE = """Review one saved question. Its old classification, statement and missing field
describe what a previous pass could not establish. Re-evaluate the original evidence
independently. A contact may now exist, an identity may now be linked or a reply
may now identify the person. Do not propose contact edits or unrelated facts.
First identify whose experience or action the primary span actually describes.
For an unquoted first-person account use original_speaker_ref. It can identify
the author without an address-book match. Do not transfer a speaker's identity
to someone they mention, a quotation, a forwarded author or an addressee.
Use reply_to_ref and thread_parent_ref to find the original turn. A direct answer
can identify a referent only when the cited exchange makes that clear. Cite both turns.
For example, an author saying they collect maps describes the author. The same
author reporting that a colleague collects maps leaves that colleague unidentified.
If the owner confirmed a person, check the original fact about that person.
Otherwise compare literal names, verified options and explicit links. Check the
direction of relationship edges and whose perspective a family role belongs to.
relationship_type describes from_ref relative to to_ref. reciprocal_type is the reverse.
Links can distinguish participants when the source explicitly identifies their role.
Proximity, a shared topic, a family connection or a sole suggestion alone cannot.
If several people fit, the needed person is absent or evidence conflicts, keep
the question open. Lack of a contact never means the underlying fact is unsupported."""

DECISION = """Select identity_basis for this decision. For resolved use original_speaker,
owner_answer, explicit_name, naming_option, clarification or confirmed_link.
Use explicit_name for an unambiguous multi-part name in a cited span. Use
naming_option when selecting a numbered convention or participant. Use
confirmed_link only for a supplied contact_ref or confirmed_contact_ids.
For waiting use no_matching_person, competing_people, unclear_referent, indirect_speech,
conflict or missing_context. Use unsupported with no_durable_fact only if the
primary evidence itself does not support a durable fact. Never discard an otherwise
supported claim because identity remains open."""


def annotate(sources, primary, context):
    """Expose typed, authorized refs. Never identify forwarded or unknown authors."""
    people = {p["identity_id"]: p for p in context.get("people", [])}
    supplied = {s["ref"] for s in sources}
    for source in sources:
        meta = source["metadata"]
        if source["ref"] == primary["ref"]:
            for key, ref in primary.get("review_links", {}).items():
                if ref in supplied:
                    meta[key] = ref
        if source["kind"] == "chat":
            meta["original_speaker_ref"] = "self"
        if source["kind"] != "message" or meta.get("forwarded") is not False:
            continue
        if meta.get("outgoing") is True:
            meta["original_speaker_ref"] = "self"
        elif meta.get("outgoing") is False:
            person = people.get(meta.get("identity_id"))
            if person and not person.get("is_self"):
                meta["original_speaker_ref"] = "identity:" + person["identity_id"]


def decision_basis(result, payload):
    """A model-supplied label can block a resolution, never authorize one."""
    basis = result.get("identity_basis")
    decision = result.get("wait_outcome")
    if decision == "unsupported":
        if basis != "no_durable_fact" or result.get("deferred_claims"):
            result["wait_outcome"] = "waiting"
            result["basis_blocked"] = True
        return
    if not basis or decision != "resolved" or len(result["findings"]) != 1:
        return
    item = result["findings"][0]
    primary = payload["primary_refs"][0]
    meta = next(s["metadata"] for s in payload["sources"] if s["ref"] == primary)
    refs = {item["subject_ref"], *item.get("related_subjects", [])}
    citations = {e["ref"] for e in item["evidence"]}
    blocked = basis not in RESOLUTION
    if basis == "original_speaker":
        blocked = (
            not meta.get("original_speaker_ref")
            or item["subject_ref"] != meta["original_speaker_ref"]
        )
    elif basis == "owner_answer":
        answer = payload.get("confirmed_wait_ref")
        allowed = {answer}
        if answer and meta.get("sender_contact_ref") == answer:
            allowed.add(meta.get("original_speaker_ref"))
        blocked = not answer or not refs.intersection(allowed)
    elif basis == "naming_option":
        blocked = (result.get("naming_binding") or {}).get("contact_ref") not in refs
    elif basis == "clarification":
        blocked = not (citations - {primary})
    elif basis == "confirmed_link":
        confirmed = {contact_ref(c) for c in meta.get("confirmed_contact_ids") or []}
        if meta.get("contact_ref"):
            confirmed.add(meta["contact_ref"])
        blocked = not refs.intersection(confirmed)
    if blocked:
        result["wait_outcome"] = "waiting"
        result["findings"] = []
        result["basis_blocked"] = True


def cited_person(finding, contacts):
    """Match one complete or abbreviated name inside a single validated span."""
    refs = {finding["subject_ref"], *finding.get("related_subjects", [])}
    first = {
        words[0]
        for c in contacts
        if contact_ref(c["contact_id"]) in refs
        for label in [c.get("display_name"), *(c.get("aliases") or [])]
        if (words := normalize_search_text(label).split())
    }
    for evidence in finding["evidence"]:
        for spellings in contact_names.mentions(contacts, evidence["quote"], first).values():
            for spelling in sorted(spellings):
                match = contact_names.unique_target(contacts, spelling)
                if match and contact_ref(match["contact_id"]) in refs:
                    return spelling, match["contact_id"]
    return None
