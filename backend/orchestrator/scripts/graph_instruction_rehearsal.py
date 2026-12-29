"""Rehearse a legacy upgrade and owner-scoped instruction lifecycle on an empty local fixture."""

import os
import re


def run():
    target = os.environ["POSTGRES_DB"]
    if os.environ["POSTGRES_HOST"] != "127.0.0.1" or not re.fullmatch(
        "graph_release_fixture_[a-f0-9]{32}", target
    ):
        raise ValueError("Requires a disposable local graph release fixture")
    import graph_clean_install
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import contact_names
    import db
    import graph_knowledge
    import knowledge
    import knowledge_naming
    import user_rules
    from agents.contacts.resolver import _resolve_contact_via_hard_rules
    from db_migrations import run_pending_migrations
    from graph_request_context import as_viewer
    from prompts.context import get_user_context
    from routes import rules

    owner, other = "first@example.com", "other@example.com"
    params = {
        name.lower(): os.environ["POSTGRES_" + name]
        for name in ("USER", "PASSWORD", "HOST", "PORT")
    }
    graph_clean_install.install(params, target, convert_now=False)
    run_pending_migrations(through="0142", graph_startup=lambda *_: None)
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO user_facts(fact_id,user_email,content,fact_mode,rule_type,rule_scope,rule_payload)
            VALUES('old',%s,'Use the short name','hard_rule','entity_alias','{contact_resolution}','{}'),
                  ('other',%s,'Short replies','hard_rule','entity_alias','{contact_resolution}',
                  '{"alias_text":"Sam","target_text":"Sam Jones"}')""",
            (owner, other),
        )
        conn.commit()
    run_pending_migrations(through="0143", graph_startup=lambda *_: None)
    with db.get_conn() as conn:
        for index, reason in enumerate(
            ("missing_wait_decision", "missing_quote", "missing_wait_decision")
        ):
            sid = conn.execute(
                """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
                VALUES('message',%s,%s,%s,'{"text":"Example"}') RETURNING source_id""",
                (f"example-{index}", owner, str(index)),
            ).fetchone()["source_id"]
            conn.execute(
                """INSERT INTO knowledge_learning(user_email,source_id,status,attempts,lease_token,
                    lease_until,error_code,error_details)
                VALUES(%s,%s,'failed',3,'expired',CASE WHEN %s THEN now()+interval '1 hour' END,
                    'invalid_evidence',jsonb_build_object('details',jsonb_build_object('reason',%s::text)))""",
                (owner, sid, index == 2, reason),
            )
            conn.execute(
                """INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,wake)
                VALUES(%s,%s,0,'example','{"reason":"ambiguous_person"}','{}','{"contact":"identity_review"}')""",
                (owner, sid),
            )
        for expired in (False, True):
            sid = conn.execute(
                """INSERT INTO intelligence_sources(kind,entity_id,owner_email,fingerprint,payload)
                VALUES('message',%s,%s,%s,'{"text":"Example"}') RETURNING source_id""",
                (f"review-{expired}", owner, str(expired)),
            ).fetchone()["source_id"]
            conn.execute(
                "INSERT INTO knowledge_learning(user_email,source_id,status) VALUES(%s,%s,'deferred')",
                (owner, sid),
            )
            conn.execute(
                """INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,review_until)
                VALUES(%s,%s,0,'review','{"reason":"ambiguous_person"}','{}',now()+%s*interval '1 day')""",
                (owner, sid, -1 if expired else 1),
            )
        conn.commit()
    run_pending_migrations(through="0145", graph_startup=lambda *_: None)
    with db.get_conn() as conn:
        conn.execute("""INSERT INTO knowledge_waits(user_email,source_id,part,claim_key,claim,contacts,review_until)
            SELECT user_email,source_id,part,r, jsonb_build_object('reason',r), '{}', review_until
            FROM knowledge_waits CROSS JOIN unnest(ARRAY['pending_contact','missing_identity']) r
            WHERE claim_key='review'""")
        conn.commit()
    run_pending_migrations()
    import knowledge_question_admission

    with as_viewer(owner), db.get_conn() as conn:
        # Admission can run alongside a scheduled identity review without
        # completing it or changing the learning receipt.
        cur = conn.cursor()
        pending = knowledge_question_admission.reserve(cur, owner)
        assert pending and pending["question_state"] == "pending" and pending["recheck_identity"]
        assert knowledge_question_admission.save(cur, pending, "no_target")
        conn.rollback()
    with db.get_conn() as conn:
        assert [
            x["recheck_identity"]
            for x in conn.execute(
                "SELECT recheck_identity FROM knowledge_waits WHERE claim_key='review' ORDER BY source_id"
            )
        ] == [True, False]
        assert (
            conn.execute("""SELECT count(*) n FROM knowledge_waits
            WHERE claim_key IN ('pending_contact','missing_identity') AND recheck_identity
            AND review_until>now()""").fetchone()["n"]
            == 2
        )
        assert not conn.execute(
            """SELECT FROM knowledge_waits WHERE review_until<=now() AND recheck_identity"""
        ).fetchone()
        jobs = conn.execute(
            """SELECT status,attempts,lease_token FROM knowledge_learning
            WHERE user_email=%s AND error_code='invalid_evidence' ORDER BY source_id""",
            (owner,),
        ).fetchall()
        assert [j["status"] for j in jobs] == ["pending", "failed", "failed"]
        assert jobs[0]["attempts"] == 0 and jobs[0]["lease_token"] is None
    app = FastAPI()
    app.include_router(rules.create_rules_router())
    app.dependency_overrides[rules.get_current_user] = lambda: {"email": owner}
    with as_viewer(owner), TestClient(app) as client:
        url = "/mobile/rules"
        rows = client.get(url).json()["rules"]
        assert len(rows) == 1 and rows[0]["rule_id"] == "old"
        assert client.patch(
            url + "/old",
            json={"content": rows[0]["content"], "alias_text": "Jo", "target_text": "Jo Ellis"},
        ).is_success
        assert "Jo Ellis" in user_rules.get_rules_context(owner, scope="contact_resolution")
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute("""INSERT INTO contacts(contact_id,display_name,aliases) VALUES
                ('jo1','Jó Robin Ellis',ARRAY['Jay Ellis']), ('jo2','Jo Reed','{}')""")
            assert contact_names.resolve_target(cur, owner, "Jo Robin")["contact_id"] == "jo1"
            assert contact_names.resolve_target(cur, owner, "Jo Ellis")["contact_id"] == "jo1"
            assert contact_names.resolve_target(cur, owner, "Jay Ellis")["contact_id"] == "jo1"
            source = {
                "kind": "chat",
                "text": "Jo came to visit.",
                "pending_claim": {"reason": "ambiguous_person", "statement": "Jo visited."},
            }
            people = knowledge_naming.review_contacts(cur, owner, source)
            assert {c["contact_id"] for c in people} == {"jo1", "jo2"}
            assert knowledge_naming.choices(cur, owner, source, people) == [
                {"name": "jo", "contact_ref": "contact:jo1", "origin": "explicit_alias"}
            ]
            conn.commit()
            assert _resolve_contact_via_hard_rules(owner, "Jo")["contact_id"] == "jo1"
            cur.execute("INSERT INTO contacts(contact_id,display_name) VALUES('jo3','Jo Ellis')")
            assert not contact_names.resolve_target(cur, owner, "Jo Ellis")
            assert not knowledge_naming.choices(cur, owner, source, people)
            conn.commit()
            assert not _resolve_contact_via_hard_rules(owner, "Jo")
        assert not user_rules.get_rules_context(owner, scope="agent_global")
        assert client.delete(url + "/other").status_code == 404
        assert client.post(url + "/other/demote").status_code == 404
        rule = client.post(url, json={"content": "Use plain language"}).json()
        path = url + "/" + rule["rule_id"]
        body = {"content": "Prefer concise replies"}
        assert client.patch(path, json=body).is_success
        assert body["content"] in user_rules.get_rules_context(owner, scope="event_command")
        assert client.post(path + "/demote").is_success
        [fact] = knowledge.list_items(owner, subject="self", profile=True)
        assert fact["statement"] == body["content"] and fact["evidence"]
        ident = fact["knowledge_id"]
        with db.get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """UPDATE knowledge_summaries SET rendered_version=version,summary='Example'
                WHERE user_email=%s AND subject_ref='self' RETURNING subject_node,version""",
                (owner,),
            )
            summary = cur.fetchone()

            def visible():
                cur.execute("SELECT summary FROM graph_visible_summaries WHERE subject_ref='self'")
                return (cur.fetchone() or {}).get("summary")

            assert not visible()
            cur.execute(
                """INSERT INTO graph_summary_pins
                SELECT %s,%s,%s,assertion_id,graph_version FROM graph_knowledge_items
                WHERE knowledge_id=%s RETURNING assertion_id""",
                (owner, summary["subject_node"], summary["version"], ident),
            )
            node = cur.fetchone()["assertion_id"]
            assert visible() == "Example"
            cur.execute("RESET ROLE")
            cur.execute("DELETE FROM graph_read_grants WHERE node_id=%s", (node,))
            assert cur.rowcount > 0
            cur.execute("SET LOCAL ROLE brain_personal")
            assert not visible()
            conn.rollback()
        with db.get_conn() as conn:

            def indexed():
                return conn.execute(
                    "SELECT 1 FROM graph_profile_search WHERE assertion_id=%s", (node,)
                ).fetchone()

            assert indexed()
            conn.execute("RESET ROLE")
            conn.execute(
                "UPDATE graph_claim_keys SET embedding=NULL,embedding_version=NULL WHERE assertion_id=%s",
                (node,),
            )
            conn.execute(
                "UPDATE graph_assertion_versions SET qualifiers='{}' WHERE assertion_id=%s", (node,)
            )
            assert not indexed()
            conn.rollback()
        knowledge.vector_for = lambda _: None
        assert body["content"] in get_user_context(owner, "concise")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE graph_claim_keys SET embedding=ARRAY[1,0]::float8[],embedding_version=%s WHERE knowledge_id=%s",
                (fact["graph_version"], ident),
            )
            conn.commit()
        knowledge.vector_for = lambda _: [1, 0]
        assert body["content"] in get_user_context(owner, "brevity")
        assert (
            client.post(url, json={"knowledge_id": ident, "content": "Different text"}).status_code
            == 409
        )
        _reuse_summary(owner)
        promoted = client.post(url, json={"knowledge_id": ident, **body}).json()
        with db.get_conn() as conn, conn.cursor() as cur:
            attempted = {
                "subject_ref": "self",
                "predicate": fact["predicate"],
                "statement": "Replace the rule",
                "user_confirmed": True,
                "evidence": fact["evidence"],
                "existing_id": ident,
            }
            assert graph_knowledge.save(cur, owner, attempted) == "facts_protected"
            assert body["content"] in user_rules.learning_rules(cur, owner)
        assert not knowledge.personal_matches(owner, "concise")
        assert not knowledge.change(owner, ident, statement="Overwritten")
        assert not knowledge.change(owner, ident, delete=True)
        assert client.delete(url + "/" + promoted["rule_id"]).status_code == 204
        assert not knowledge.list_items(owner, subject="self")
        for number in range(13):
            assert client.post(url, json={"content": f"Example instruction {number}."}).is_success
        assert (
            user_rules.get_rules_context(owner, scope="agent_global").count("Example instruction ")
            == 13
        )
    with as_viewer(other):
        with db.get_conn() as conn:
            assert not conn.execute(
                "SELECT 1 FROM graph_profile_search WHERE user_email=%s", (owner,)
            ).fetchone()
        assert [x["rule_id"] for x in user_rules.list_rules(other)] == ["other"]
        assert "Sam Jones" in user_rules.get_rules_context(other, scope="contact_resolution")
    _review_message_links(owner, other)
    _review_slack_links(owner, other)
    print("Graph instruction rehearsal passed")


def _reuse_summary(owner):
    from unittest.mock import patch

    import db
    import knowledge_jobs

    def dirty():
        with db.get_conn() as conn:
            conn.execute(
                """UPDATE knowledge_summaries SET version=version+1,history_dirty=false,
                summary=NULL,next_attempt_at=now(),last_success_at=now()-interval '6 minutes'
                WHERE user_email=%s AND subject_ref='self'""",
                (owner,),
            )
            conn.commit()

    with patch.object(
        knowledge_jobs, "_summary_response", return_value={"summary": "Example"}
    ) as model:
        for _ in range(2):
            dirty()
            assert knowledge_jobs.summarize_once([owner])
            with db.get_conn() as conn:
                assert (
                    conn.execute(
                        "SELECT summary FROM graph_visible_summaries WHERE subject_ref='self'"
                    ).fetchone()["summary"]
                    == "Example"
                )
        assert model.call_count == 1
        with patch("user_rules.get_rules_context", return_value="A different instruction"):
            dirty()
            assert knowledge_jobs.summarize_once([owner])
            assert model.call_count == 2


def _review_message_links(owner, other):
    import db
    import intelligence
    import knowledge_jobs
    import knowledge_review_people as r
    import messaging_archive as archive
    from graph_request_context import as_viewer

    a = archive.set_connection(owner, True)

    def send(n, outgoing, reply=None, forwarded=False):
        sender = "15555550100@s.whatsapp.net" if outgoing else "15555550101@s.whatsapp.net"
        sent = f"2026-01-03T12:00:0{n}+00:00"
        archive.stage_records(
            a["account_id"],
            a["generation"],
            [
                {
                    "kind": "message",
                    "origin": "live",
                    "chat": "15555550101@s.whatsapp.net",
                    "sender": sender,
                    "self_jid": "15555550100@s.whatsapp.net",
                    "id": str(n),
                    "sent_at": sent,
                    "effective_at": sent,
                    "outgoing": outgoing,
                    "name": "Jo Ellis",
                    "title": "",
                    "body": "A new keyboard arrived.",
                    "attachments": [],
                    "reply_id": reply,
                    "forwarded": forwarded,
                }
            ],
        )
        archive.drain_once()

    send(1, False)
    send(2, True, "1")
    send(3, False, forwarded=True)
    with db.get_conn() as conn:
        rows = conn.execute(
            """SELECT m.external_id,m.sender_identity_id,s.source_id FROM messaging_messages m JOIN intelligence_sources s ON s.entity_id=m.message_id WHERE s.kind='message' AND m.external_id IN ('1','2','3') ORDER BY 1"""
        ).fetchall()
        assert len(rows) == 3
    archive.link_identity(owner, rows[0]["sender_identity_id"], "jo1")
    with as_viewer(owner), db.get_conn() as conn:
        roles = [
            {(c["contact_id"], c["role"]) for c in r.message_people(conn.cursor(), owner, row)}
            for row in rows
        ]
        assert roles == [
            {("jo1", "sender")},
            {("jo1", "direct_peer"), ("jo1", "reply_author"), ("jo1", "nearby_speaker")},
            {("jo1", "nearby_speaker")},
        ]
        claim = {
            "reason": "ambiguous_person",
            "candidate_refs": [],
            "supporting_refs": [],
            "statement": "They received a keyboard.",
        }
        batch = knowledge_jobs.source_batch(
            {
                "source_id": rows[1]["source_id"],
                "part": 0,
                "user_email": owner,
                "wait": {"claim": claim, "wake": {"contact": "identity_review"}},
            }
        )
        primary = next(row for row in batch if not row["supporting"])
        parent_ref = f"{rows[0]['source_id']}:0"
        assert primary["review_links"] == {"reply_to_ref": parent_ref}
        assert (
            sum(
                row["ref"] == parent_ref and row.get("required_support", False) and not row["skip"]
                for row in batch
            )
            == 1
        )
        conn.execute(
            """SELECT graph_store_claim('candidate-background',NULL,
            '{"subject_ref":"contact:jo1","status":"current","predicate":"equipment",
              "statement":"A keyboard arrived."}'::jsonb,'{}'::text[],
            jsonb_build_array(jsonb_build_object('source_id',%s::bigint,'part',0,
            'quote','A new keyboard arrived.')))""",
            (rows[0]["source_id"],),
        )
        conn.commit()
        context = intelligence.context_for(owner, batch, knowledge_only=True)
        assert [f["statement"] for f in context["review_background"]] == ["A keyboard arrived."]
        assert "contact_proposals" not in context
        primary["pending_claim"] = {**claim, "reason": "pending_contact"}
        assert (
            intelligence.context_for(owner, batch, knowledge_only=True)["contact_proposals"] == []
        )
        primary["pending_claim"] = claim
        assert context["review_candidates"] == [
            {"contact_ref": "contact:jo1", "reasons": ["direct_peer", "nearby_speaker", "reply_author"]}
        ]
        conn.execute("RESET ROLE")
        conn.execute(
            """DELETE FROM graph_read_grants WHERE node_id=(
            SELECT node_id FROM graph_node_origins
            WHERE relation='messaging_identities' AND row_key=jsonb_build_array(%s::text))""",
            (rows[0]["sender_identity_id"],),
        )
        conn.execute("SET LOCAL ROLE brain_personal")
        assert not r.message_people(conn.cursor(), owner, rows[1])
        conn.rollback()
        assert r.context_current(conn.cursor(), owner, primary, context)
        conn.execute("RESET ROLE")
        conn.execute(
            """DELETE FROM graph_read_grants WHERE node_id=(
             SELECT node_id FROM graph_node_origins WHERE relation='messaging_messages'
             AND row_key=jsonb_build_array((SELECT entity_id FROM intelligence_sources WHERE source_id=%s)))""",
            (rows[0]["source_id"],),
        )
        conn.execute("SET LOCAL ROLE brain_personal")
        assert not r.context_current(conn.cursor(), owner, primary, context)
        conn.rollback()
    with as_viewer(other), db.get_conn() as conn:
        assert not r.candidate_history(conn.cursor(), other, {"contact:jo1"})
        assert not r.parent_sources(conn.cursor(), other, primary)
        assert not r.message_people(conn.cursor(), other, rows[0])


def _review_slack_links(owner, other):
    from datetime import datetime, timezone

    import db
    import knowledge_review_people as people
    import messaging_archive as archive
    from graph_request_context import as_viewer
    from slack_api import actor_key, chat_key

    sent = datetime.now(timezone.utc).isoformat()
    for team in ("TONE", "TTWO"):
        channel = chat_key(team, "CMAIN")
        me = actor_key(team, "UOWNER")
        with db.get_conn() as conn:
            conn.execute(
                """INSERT INTO messaging_accounts(account_id,user_email,provider,enabled,self_jid,slack_workspace_id)
                VALUES (%s,%s,'slack',true,%s,%s)""",
                (team, owner, me, team),
            )
            conn.execute(
                """INSERT INTO messaging_sources(account_id,source_key,kind,title,selected,archive_chat,selection_version)
                VALUES (%s,'CMAIN','channel','Synthetic',TRUE,%s,1)""",
                (team, channel),
            )
            conn.commit()
        assert (
            archive.stage_records(
                team,
                0,
                [
                    {
                        "kind": "message",
                        "origin": "live",
                        "chat": channel,
                        "conversation_kind": "group",
                        "id": "1900000000.000001",
                        "sent_at": sent,
                        "effective_at": sent,
                        "sender": actor_key(team, "UEXAMPLE"),
                        "self_jid": me,
                        "outgoing": False,
                        "name": "Jo",
                        "title": "Synthetic",
                        "body": "Ask <@UEXAMPLE> for the keyboard.",
                        "attachments": [],
                        "reply_id": None,
                        "forwarded": False,
                    }
                ],
                selection_version=1,
            )
            == 1
        )
        archive.drain_once()
    with db.get_conn() as conn:
        rows = conn.execute("""SELECT m.account_id,m.sender_identity_id,s.entity_id,s.kind,s.payload,m.body AS text
            FROM messaging_messages m JOIN intelligence_sources s ON s.entity_id=m.message_id AND s.kind='message'
            WHERE m.account_id IN ('TONE','TTWO') ORDER BY m.account_id""").fetchall()
    assert len(rows) == 2
    archive.link_identity(
        owner, rows[0]["sender_identity_id"], "jo1", provider=archive.Provider.SLACK
    )
    with as_viewer(owner), db.get_conn() as conn:
        cur = conn.cursor()
        assert people.slack_links(cur, owner, rows[0]) == [
            {"token": "<@UEXAMPLE>", "subject_ref": "contact:jo1"}
        ]
        assert not people.slack_links(cur, owner, rows[1])
        assert not people.slack_links(
            cur, owner, {**rows[0], "payload": {**rows[0]["payload"], "forwarded": True}}
        )
    with as_viewer(other), db.get_conn() as conn:
        assert not people.slack_links(conn.cursor(), other, rows[0])


if __name__ == "__main__":
    run()
