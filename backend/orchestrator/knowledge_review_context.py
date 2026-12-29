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
    "direct_mention",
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
A pending_contact label does not mean someone is creating a contact. The
contact_proposals field describes visible proposals citing this source, if checked.
Even an accepted proposal can concern somebody else. Recheck the named person.
Use candidate_background only to compare people against distinguishing details
in this exchange. It is not evidence for the claim. Do not copy background
facts into the finding. Do not count unrelated participants as competing people.
Use competing_people only when at least two people genuinely fit the same
reference. If deferring, describe the specific missing link in the deferred
claim's missing field, without guessing or making up a question about a new fact.
First check whether identifying a person would actually establish a durable
fact. A missing topic, unresolved task reference, casual acknowledgment or
one-off request for access alone is not a lasting fact about a person.
A question about whether something happened cannot establish that it happened.
Do not discard a fact just because the supplied excerpt lacks part of the source.
Use missing_context for incomplete evidence.
First identify whose experience or action the primary span actually describes.
For an unquoted first-person account use original_speaker_ref. It can identify
the author without an address-book match. Do not transfer a speaker's identity
to someone they mention, a quotation, a forwarded author or an addressee.
Use reply_to_ref and thread_parent_ref to find the original turn. A direct answer
can identify a referent only when the cited exchange makes that clear. Cite both turns.
For example, an author saying they collect maps describes the author. The same
author reporting that a colleague collects maps leaves that colleague unidentified.
If the owner confirmed a person, check the original fact about that person.
Otherwise compare literal names, verified options and explicit links.
For the owner's own unqualified use of a name, apply an explicit_alias option
when the cited words refer to a participant and no contrary evidence appears.
Another contact sharing that first name alone does not override the convention.
Never transfer the owner's convention to another speaker or forwarded text.
A direct_mention links a literal Slack token to its supplied subject_ref only.
Cite the token and the claim. It does not identify a speaker or prove a role. Check the
direction of relationship edges and whose perspective a family role belongs to.
relationship_type describes from_ref relative to to_ref. reciprocal_type is the reverse.
Links can distinguish participants when the source explicitly identifies their role.
Proximity, a shared topic, a family connection or a sole suggestion alone cannot.
If several people fit, the needed person is absent or evidence conflicts, keep
the question open. Lack of a contact never means the underlying fact is unsupported."""

DECISION = """Select an available identity_basis from the schema. For resolved use original_speaker,
owner_answer, explicit_name, naming_option, clarification, direct_mention or confirmed_link.
Use explicit_name for an unambiguous multi-part name in a cited span, including
a first name and a distinctive middle or last name. Cite that exact span.
A single name from a profile or the saved question does not qualify. Use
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
            if links := context.get("review_mentions"):
                meta["direct_mentions"] = links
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
    elif basis == "direct_mention":
        blocked = not any(m["subject_ref"] in refs for m in meta.get("direct_mentions", []))
    elif basis == "confirmed_link":
        confirmed = {contact_ref(c) for c in meta.get("confirmed_contact_ids") or []}
        if meta.get("contact_ref"):
            confirmed.add(meta["contact_ref"])
        blocked = not refs.intersection(confirmed)
    if blocked:
        result["wait_outcome"] = "waiting"
        result["findings"] = []
        result["basis_blocked"] = True


def cited_person(finding, contacts, binding=None):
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
                if not match or contact_ref(match["contact_id"]) not in refs:
                    continue
                if binding and (
                    binding.get("spelling") != spelling
                    or binding["contact_ref"] != contact_ref(match["contact_id"])
                ):
                    continue
                return spelling, match["contact_id"]
    return None


def available_bases(payload):
    """Offer only decision grounds that exist in this particular request."""
    primary = payload["primary_refs"][0]
    meta = next(s["metadata"] for s in payload["sources"] if s["ref"] == primary)
    available = {
        "original_speaker": meta.get("original_speaker_ref"),
        "owner_answer": payload.get("confirmed_wait_ref"),
        "direct_mention": meta.get("direct_mentions"),
        "explicit_name": True,
        "naming_option": payload.get("naming_options"),
        "clarification": any(s["ref"] != primary for s in payload["sources"]),
        "confirmed_link": meta.get("contact_ref") or meta.get("confirmed_contact_ids"),
    }
    return [basis for basis in BASIS if available.get(basis, True)]


def explicit_binding(options, proposed, reconciled, rows, contacts):
    """Bridge a literal name to the same verified option even if its number was omitted."""
    import intelligence
    import knowledge_naming

    matching = [o for o in options if o["origin"] == "source_name"]
    if not matching:
        return None
    for result in (proposed, reconciled):
        if len(result["findings"]) != 1:
            return None
        finding = result["findings"][0]
        evidence = intelligence.evidence_for(finding, rows)
        refs = {finding["subject_ref"], *finding.get("related_subjects", [])}
        matching = [
            option
            for option in matching
            if option["contact_ref"] in refs
            and result.get("naming_binding", option) == option
            and knowledge_naming.applies(
                option, option["contact_ref"], option["name"], evidence, contacts
            )
        ]
    return matching[0] if len(matching) == 1 else None


def background(context, anchors, visible, words, now):
    """Balance independent, current context across candidates, without adding citation refs."""
    sources = {str(s["source_id"]) for s in context["source_context"] if "source_id" in s}
    targets = set(anchors) & {c["subject_ref"] for c in visible["contacts"]}
    subjects = {ref: ref for ref in targets}
    for person in visible["people"]:
        if person.get("contact_id") and contact_ref(person["contact_id"]) in targets:
            subjects[person["subject_ref"]] = contact_ref(person["contact_id"])
    grouped = {}
    for fact in context.get("review_background", []):
        target = subjects.get(fact.get("subject_ref"))
        if (
            not target
            or fact.get("status") != "current"
            or fact.get("inferred")
            or fact.get("deleted_at")
        ):
            continue
        if fact.get("valid_from") and fact["valid_from"] > now:
            continue
        if fact.get("valid_until") and fact["valid_until"] <= now:
            continue
        evidence = fact.get("evidence") or []
        if not evidence or any(
            not isinstance(e, dict) or not e.get("source_id") or str(e["source_id"]) in sources
            for e in evidence
        ):
            continue
        text = fact.get("statement") or ""
        if not text or len(text) > 320:
            continue
        score = len(words.intersection(normalize_search_text(text).split()))
        grouped.setdefault(target, []).append((score, text))
    # One fact per person before any second fact. Preserve recency on ties.
    ranked = {k: sorted(v, key=lambda x: -x[0]) for k, v in grouped.items()}
    return [
        {"contact_ref": ref, "statement": facts[i][1]}
        for i in range(2)
        for ref, facts in ranked.items()
        if len(facts) > i
    ][:12]


def cited_mentions(finding, primary, mentions):
    """Return the exact people whose tokens survive in cited primary spans."""
    refs = {finding["subject_ref"], *finding.get("related_subjects", [])}
    return {
        link["subject_ref"]
        for link in mentions
        if link["subject_ref"] in refs
        for citation in finding["evidence"]
        if citation["ref"] == primary and link["token"] in citation["quote"]
    }
