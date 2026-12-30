"""Bounded social context for blind identity comparisons. Never source evidence."""

from collections import Counter, defaultdict

import graph_associations
from knowledge_references import contact_ref
from observability import learning_activity


def neighborhood(context, profiles, actors, names):
    counts = Counter(n.casefold() for n in names.values() if n)
    unique = {r for r, n in names.items() if n and counts[n.casefold()] == 1}
    edges = defaultdict(list)
    for edge in context.get("contact_relationships", []):
        a, b = contact_ref(edge["from_contact_id"]), contact_ref(edge["to_contact_id"])
        if a == b or a not in names or b not in names:
            continue
        for ref, peer, label in ((a, b, "relationship_type"), (b, a, "reciprocal_type")):
            if role := edge.get(label):
                if (peer, role) not in edges[ref]:
                    edges[ref].append((peer, role))

    bridges = []
    owners = {contact_ref(c["contact_id"]) for c in context["contacts"] if c.get("is_owner")}
    for ref, profile in profiles.items():
        for peer, role in edges[ref]:
            if peer in actors:
                links = profile.setdefault("relationships", [])
                if len(links) < 4:
                    links.append({"role": role, "relative_to": names[peer]})
            if peer not in unique or peer in profiles or peer in owners:
                continue
            bridges.append((ref, peer, role))
            for actor, second in edges[peer]:
                if actor == ref or actor not in actors or actor not in unique:
                    continue
                paths = profile.setdefault("relationship_paths", [])
                if len(paths) < 3:
                    paths.append({"role": role, "relative_to": names[peer],
                                  "who_is": second, "of": names[actor]})
    return bridges


def shared_events(cur, owner, source_id, endpoints, *, minimum_links=2):
    """Check links for a small indexed window of native events, never invite lists."""
    heads = graph_associations.readable_links("""
        SELECT h.assertion_id,h.version,h.subject_id,h.object_id,e.id,e.start_date,e.title,
               co.row_key->>0 AS contact_id
        FROM recent e JOIN graph_node_origins o ON o.relation='events'
          AND o.row_key=jsonb_build_array(e.id::text)
        JOIN graph_binary_heads h ON h.subject_id=o.node_id AND h.predicate='EVENT_CONTACT'
        JOIN graph_node_origins co ON co.node_id=h.object_id AND co.relation='contacts'
        WHERE co.row_key->>0=ANY(%s::text[])
    """)
    learning_activity.execute(
        cur, "review_shared_events",
        f"""WITH recent AS MATERIALIZED (
            SELECT e.id,e.start_date,left(e.title,120) AS title
            FROM intelligence_sources s JOIN events e ON e.owner_email=s.owner_email
              AND e.start_date BETWEEN s.learning_at-interval '7 days' AND s.learning_at+interval '1 day'
            WHERE s.source_id=%s AND s.owner_email=%s AND s.kind IN ('message','event','chat')
              AND s.duplicate_of_source_id IS NULL AND NOT e.is_cancelled
              AND nullif(e.external_id,'') IS NULL
              AND (e.raw='{{}}'::jsonb OR e.raw->>'source' IN ('event_command','mobile_event_editor','proposed_events'))
              AND NOT (e.raw ?| ARRAY['calendarProvider','attendees'])
            ORDER BY e.start_date DESC,e.id LIMIT 24
        ) SELECT id,title,start_date,array_agg(DISTINCT contact_id) AS participants
          FROM ({heads}) readable GROUP BY id,title,start_date
          HAVING count(DISTINCT contact_id)>=%s ORDER BY start_date DESC,id""",
        (source_id, owner, sorted(r.removeprefix("contact:") for r in endpoints), minimum_links),
    )
    return cur.fetchall()


def add_events(cur, owner, primary, profiles, names, bridges, peer):
    endpoints = {peer} | {bridge for _, bridge, _ in bridges}
    if not bridges or len(endpoints) > 32:
        return
    for event in shared_events(cur, owner, primary["source_id"], endpoints):
        linked = {contact_ref(i) for i in event["participants"]}
        if peer not in linked:
            continue
        for ref, bridge, role in bridges:
            if bridge not in linked or bridge == peer or ref == peer:
                continue
            events = profiles[ref].setdefault("shared_events", [])
            if len(events) < 2:
                events.append({
                    "title": event["title"], "start": event["start_date"].isoformat(),
                    "conversation_peer": names[peer], "linked_with_peer": names[bridge],
                    "candidate_role_to_linked_person": role,
                })
