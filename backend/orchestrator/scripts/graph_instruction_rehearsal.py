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

    import db
    import graph_knowledge
    import knowledge
    import user_rules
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
    run_pending_migrations()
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
        assert [x["rule_id"] for x in user_rules.list_rules(other)] == ["other"]
        assert "Sam Jones" in user_rules.get_rules_context(other, scope="contact_resolution")
    print("Graph instruction rehearsal passed")


if __name__ == "__main__":
    run()
