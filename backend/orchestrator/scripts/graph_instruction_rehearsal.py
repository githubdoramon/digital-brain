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
        conn.commit()
    run_pending_migrations()
    with db.get_conn() as conn:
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
    print("Graph instruction rehearsal passed")


if __name__ == "__main__":
    run()
