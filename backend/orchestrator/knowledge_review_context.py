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
If you still need to defer, classify the remaining uncertainty from scratch.
Use pending_contact only for a matching pending proposal. Use missing_identity
when the person has no identifiable match, and ambiguous_person when the
referent is unclear. Return only plausible candidates for this one reference.
List useful supporting turns separately from the primary ref.
Use candidate_background only to compare people against distinguishing details
in this exchange. It is not evidence for the claim. Do not copy background
facts into the finding. Do not count unrelated participants as competing people.
Use competing_people only when at least two people genuinely fit the same
reference. Identify the distinguishing evidence still needed. A speaker,
recipient and a person being discussed can be three different people.
If deferring, describe the specific missing link in the deferred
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

CONFIRMED = """The owner has already identified the disputed person for this one claim.
Use confirmed_wait_ref for that person. The old question and proposed statement
are hypotheses. Check the original evidence for the actual fact and the person's role.
The speaker, recipient and person being discussed can differ. Do not assign quoted
or forwarded words to the speaker. A question about attendance does not prove it.
Background information and relationships are not evidence for the claim.
Do not require a surname, choose another candidate, or ask for identity again.
Never add the confirmed person to an unrelated fact. Preserve other people's roles."""

CONFIRMED_OUTCOME = """Assess fact_support only. Use supported with exactly one finding
for a lasting fact involving the confirmed person. Cite the primary source and,
when clarification_refs are supplied, a relevant clarification. A verified original
speaker may retain their linked identity. Otherwise return no findings. Use
different_person for contrary attribution, incomplete for insufficient context,
routine for transient logistics and not_asserted for a question or speculation.
If unsure, use incomplete."""


INTAKE = """Review identity and the proposed fact separately for each source. The original
speaker, addressed recipient and person being discussed can be different. Only an exact
direct_mentions token identifies its linked person. Use original_speaker_ref for clear
first-person speech, including an implicit subject. Never transfer it to quoted speech.
Read linked replies and thread parents before interpreting short answers. The source's
participant_context describes graph roles, not proof of identity. direct_peer is the
recipient of an outgoing direct message. Other speakers, attendance and name matches
are clues, never permission to guess. An incomplete_roster may omit competing people.
Check names against owner rules, conflicting
spellings and relationships. Never apply one source's links to another source.
Before deferring, assume the person were known. Would the cited statement establish
a lasting fact? Only ask about identity when that would unlock a specific useful claim.
Do not defer ordinary coordination, unasserted speculation or a missing topic."""


def annotate(sources, primary, context):
    """Expose typed, authorized refs. Never identify forwarded or unknown authors."""
    people = {p["identity_id"]: p for p in context.get("people", [])}
    supplied = {s["ref"] for s in sources}
    for source in sources:
        meta = source["metadata"]
        if primary and source["ref"] == primary["ref"]:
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


def annotate_intake(sources, rows, context, visible):
    """Scope verified links to the original source part even inside a mixed batch."""
    annotate(sources, None, context)
    supplied = {s["ref"] for s in sources}
    roles = {r["ref"]: r for r in context.get("source_roles", [])}
    by_ref = {r["ref"]: r for r in rows}
    for source in sources:
        ref = source["ref"]
        if ref not in roles:
            continue
        meta = source["metadata"]
        for key, target in by_ref[ref].get("review_links", {}).items():
            if target in supplied:
                meta[key] = target
        if mentions := [
            m
            for m in roles[ref]["mentions"]
            if m["subject_ref"] == "self" or m["subject_ref"] in visible
        ]:
            meta["direct_mentions"] = mentions
        if actors := [a for a in roles[ref]["actors"] if a["contact_ref"] in visible]:
            meta["participant_context"] = actors


def project_intake(request):
    """Keep only references whose profiles and source parts survived both budgets."""
    ctx = request["context"]
    contacts = {c["subject_ref"] for c in ctx.get("contacts", [])}
    speakers = {p["subject_ref"] for p in ctx.get("people", [])}
    supplied = {s["ref"] for s in request["sources"]}
    sources = []
    for source in request["sources"]:
        meta = dict(source.get("metadata", {}))
        for key in ("reply_to_ref", "thread_parent_ref"):
            if meta.get(key) not in supplied:
                meta.pop(key, None)
        if meta.get("sender_contact_ref") not in contacts:
            meta.pop("sender_contact_ref", None)
        if meta.get("original_speaker_ref") not in speakers | {"self"}:
            meta.pop("original_speaker_ref", None)
        for key, field in (("participant_context", "contact_ref"), ("direct_mentions", "subject_ref")):
            if key in meta:
                kept = [row for row in meta[key] if row[field] in contacts or row[field] == "self"]
                if len(kept) != len(meta[key]):
                    meta["incomplete_roster"] = True
                meta[key] = kept
        sources.append({**source, "metadata": meta})
    request["sources"] = sources
    if "contact_relationships" in ctx:
        ctx["contact_relationships"] = [
            edge for edge in ctx["contact_relationships"]
            if {edge["from_ref"], edge["to_ref"]} <= contacts
        ]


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
        blocked = not answer or primary not in citations or not refs.intersection(allowed)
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
