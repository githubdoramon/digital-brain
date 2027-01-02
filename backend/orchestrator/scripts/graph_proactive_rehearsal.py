"""Offline cross-owner, clock, preparation and automatic research rehearsal on a disposable graph."""

from unittest.mock import patch


def exercise_proactive(owner, other):
    from fastapi import HTTPException

    import db
    import graph_tasks
    import proactive
    import proactive_model as model
    import proactive_worker as worker
    import project_brief_trials
    from routes import feedback as cases
    from routes.proactive import Control

    with db.get_conn() as conn, conn.cursor() as cur:
        graph_tasks.bind(cur, owner)
        cur.execute(
            "INSERT INTO todos(todo_id,description,analysis_owner) VALUES('trial-test','Prepare sample',%s)",
            (owner,),
        )
        conn.commit()
    tid = proactive.start(owner, "UTC")["trial_id"]

    def feed():
        return proactive.feed(owner, tid)

    def change(**kw):
        proactive.change(owner, tid, Control(**kw))

    try:
        try:
            proactive.feed(other, tid)
            raise AssertionError("Owner boundary")
        except HTTPException as exc:
            assert exc.status_code == 404
        assert worker.tick()
        # A concurrent worker can be holding the trial lock throughout a poll.
        with proactive.session(owner) as locked:
            proactive.trial(locked, owner, tid)
            assert feed()["captured"]
        with proactive.session(owner) as cur:
            cur.execute(
                "UPDATE proactive_jobs SET due=now()+interval '1 hour' WHERE trial_id=%s AND ref<>'task:trial-test'",
                (tid,),
            )
            with cur.connection.transaction(force_rollback=True):
                exercise_review_queue(cur, tid)
        with (
            patch.object(model, "quick", return_value={"vote": "review", "confidence": 0.99}),
            patch.object(model.routing, "adapter", return_value=None),
            patch.object(model, "muse") as muse,
        ):

            def plan(action):
                return model.Assessment(
                    owner="owner",
                    value="useful",
                    resolution="unchanged",
                    request_index=None,
                    proof_index=None,
                    relevant=True,
                    reason="Preparation needed",
                    note="Sample requested",
                    evidence=[0],
                    review_hours=5,
                    opportunities=[
                        model.Opportunity(
                            action=action,
                            title="Sample",
                            purpose="Compare",
                            target=None,
                            links=[],
                            query="public sample" if action == "monitor" else "",
                            evidence=[0],
                        )
                    ],
                )

            muse.side_effect = [
                plan("prepare"),
                model.Artifact(
                    title="Compare",
                    summary="Compare materials",
                    form="brief",
                    recipients=[],
                    text="Material A fits the available space.",
                    evidence=[0],
                ),
                model.Review(
                    actor="owner",
                    voice="private",
                    audience="private",
                    contribution="usable_preparation",
                    outcome="new",
                    existing=None,
                    evidence=[0],
                ),
                model.Artifact(
                    title="Compare",
                    summary="Compare materials",
                    form="checklist",
                    recipients=[],
                    text="- Review materials",
                    evidence=[0],
                ),
                model.Review(
                    actor="owner",
                    voice="private",
                    audience="private",
                    contribution="usable_preparation",
                    outcome="material_update",
                    existing=0,
                    evidence=[0],
                ),
                plan("monitor"),
                worker.research.SearchCheck(verdict="public_gap"),
            ]
            assert worker.tick()
            assert worker.tick()
            card = feed()["work"][0]
            assert feed()["counts"]["writing"] == {"saved": 1}
            written = proactive.feed(owner, tid, activity="writing")["history"]
            assert len(written) == 1 and written[0]["result"]["reviewer"]["voice"] == "private"
            assert card["body"] == "Material A fits the available space."
            # The legacy offer button must still work on older cards.
            with proactive.session(owner) as cur:
                cur.execute(
                    """UPDATE proactive_work SET presentation=jsonb_set(presentation,'{form}','"offer_checklist"')
                    WHERE trial_id=%s AND id=%s""", (tid, card["id"]),
                )
            assert feed()["work"][0]["checklist"] == "available"
            user = {"email": owner}
            cmd = cases.Submit(kind="work", trial=tid, target=str(card["id"]),
                               version=str(card["version"]), reason="too_verbose")
            example = cases.submit(cmd, user)["id"]
            download = cases.Download(view="notes", source="proactive")
            # A concurrent publication cannot block ordinary feedback reads.
            with proactive.session(owner) as locked:
                proactive.trial(locked, owner, tid)
                with proactive.session(owner) as incoming:
                    incoming.execute(
                        "SELECT 1 FROM project_brief_trials WHERE trial_id=%s FOR KEY SHARE NOWAIT",
                        (tid,),
                    )
                    assert incoming.fetchone()
                page = cases.export_feedback(download, user)
                item = next(r for r in page["items"] if r["id"] == example)
                assert item["original"]["body"] == card["body"]
                assert "basis" not in item["original"]
                assert cases.detail(example, user)["reason"] == "too_verbose"
            assert all(
                r["id"] != example
                for r in cases.export_feedback(download, {"email": other})["items"]
            )
            try:
                cases.detail(example, {"email": other})
                raise AssertionError("Owner boundary on private feedback")
            except HTTPException as exc:
                assert exc.status_code == 404
            for _ in range(2):
                change(action="checklist", work=card["id"], version=card["version"])
            assert feed()["work"][0]["checklist"] == "pending"
            with proactive.session(owner) as cur:
                cur.execute(
                    """SELECT * FROM proactive_jobs WHERE trial_id=%s AND payload?'checklist'
                       AND finished_at IS NULL""",
                    (tid,),
                )
                (job,) = cur.fetchall()
                cur.execute(
                    "SELECT * FROM proactive_subjects WHERE trial_id=%s AND ref=%s",
                    (tid, card["ref"]),
                )
                subject = cur.fetchone()
                for pinned, status, version in [
                    (True, "ready", 1),
                    (False, "dismissed", 1),
                    (False, "ready", 2),
                ]:
                    with cur.connection.transaction(force_rollback=True):
                        cur.execute(
                            "UPDATE proactive_work SET pinned=%s,status=%s,version=%s WHERE trial_id=%s AND id=%s",
                            (pinned, status, version, tid, card["id"]),
                        )
                        assert worker.writing_context(cur, {"trial_id": tid}, job, subject) is None
            assert worker.tick()
            (second,) = feed()["work"]
            assert second["body"] == "- Review materials" and second["id"] == card["id"]
            assert second["checklist"] is None and feed()["counts"]["pending"] == 0
            assert cases.detail(example, user)["original"]["body"] == card["body"]
            try:
                cases.submit(cmd, user)
                raise AssertionError("Feedback targeted an outdated card")
            except HTTPException as exc:
                assert exc.status_code == 409
            assert cases.delete(example, user)["deleted"]
            with proactive.session(owner) as cur:
                cur.execute("SELECT count(*) n FROM feedback_cases WHERE trial_id=%s AND action='checklist'", (tid,))
                assert cur.fetchone()["n"] == 1
            with proactive.session(owner) as cur:
                # The workspace rehearsal has a user correction after the original request.
                cur.execute("""SELECT source_id FROM intelligence_sources WHERE kind='chat'
                    AND owner_email=graph_session_owner() AND payload->>'text'='Prepare the synthetic handover.'""")
                source = cur.fetchone()["source_id"]
                citation = [{"citations": [{"source_id": source}]}]
                replies = worker.turns(cur, citation, [])
                assert len(replies) == 2 and replies[-1]["passages"] == ["Use the blue revision."]
                assert worker.turns(cur, citation, [replies[-1]["ref"]]) == replies[:1]
                from psycopg.types.json import Jsonb

                from work_resolution import current_pair

                pair = [source, replies[-1]["source_id"]]
                assert current_pair(cur, owner, pair)
                assert not current_pair(cur, other, pair)
                with cur.connection.transaction(force_rollback=True):
                    cur.execute("SELECT set_config('brain.intelligence_write','on',true)")
                    cur.execute("UPDATE todos SET status='completed' WHERE todo_id='trial-test'")
                    for kind, revision in [
                        ("created", source),
                        ("completed", replies[-1]["source_id"]),
                    ]:
                        cur.execute(
                            "SELECT graph_add_task_action('trial-test',%s,%s)",
                            (kind, Jsonb([{"source_id": revision}])),
                        )
                    matched = worker.resolution_packets(cur, owner, citation, [])
                    assert [x["ref"] for x in matched] == [replies[-1]["ref"]]
                    assert not worker.resolution_packets(cur, owner, citation, [replies[-1]["ref"]])
                    assert not worker.resolution_packets(cur, other, citation, [])

                cur.execute(
                    "UPDATE proactive_work SET basis=%s WHERE trial_id=%s AND id=%s",
                    (Jsonb(citation), tid, card["id"]),
                )
                assert "task:trial-test" in worker.reply_subjects(cur, tid, {"source_id": source})
                assert not worker.reply_subjects(cur, tid, {"source_id": -1})
                sibling = worker.related_work(
                    cur, tid, {"id": "other"}, [{"ref": replies[0]["ref"]}]
                )
                assert len(sibling) == 1 and sibling[0]["id"] == str(card["id"])
                cur.execute(
                    "UPDATE proactive_subjects SET review_at=now() WHERE trial_id=%s AND ref='task:trial-test'",
                    (tid,),
                )
            assert worker.tick()
            w = feed()["work"][0]
            assert w["status"] == "approved" and w["search_at"]
            with patch.object(
                worker.news_feeds,
                "trial_search",
                return_value=[
                    {"url": "https://example.invalid/a", "title": "Sample", "summary": "Update"}
                ],
            ) as search:
                assert worker.tick()
                search.assert_called_once_with("public sample", monitor=True)
            assert feed()["work"][0]["search_at"]
            muse.side_effect = [
                model.Assessment(
                    owner="owner",
                    value="useful",
                    resolution="unchanged",
                    request_index=None,
                    proof_index=None,
                    relevant=False,
                    reason="No impact",
                    note="",
                    evidence=[],
                    review_hours=0,
                    opportunities=[],
                )
            ]
            assert worker.tick()
            assert feed()["history"][0]["trigger_kind"] == "discovery"
            assert feed()["counts"]["failed"] == 0
            with proactive.session(owner) as cur:
                assert proactive.local_news(cur, tid) == 0
                cur.execute(
                    "INSERT INTO events(id,start_date,title) VALUES('trial-agenda',now()+interval '2 days','Prepare sample materials')"
                )
            project_brief_trials.dispatch_arrivals()
            muse.side_effect = None
            muse.return_value = model.Assessment(
                owner="owner",
                value="useful",
                resolution="unchanged",
                request_index=None,
                proof_index=None,
                relevant=False,
                reason="No changes",
                note="",
                evidence=[],
                review_hours=0,
                opportunities=[],
            )
            assert worker.tick()
            assert feed()["counts"]["inbox_failed"] == 0
            assert feed()["history"][0]["trigger_kind"] == "arrival"
            arrival = feed()["history"][0]
            assert arrival["ref"] == "task:trial-test"
            change(action="exclude", job=arrival["id"])
            assert worker.tick()
            assert next(x for x in feed()["history"] if x["id"] == arrival["id"])["result"][
                "excluded"
            ]
            item = next(x for x in feed()["subjects"] if x["ref"] == "task:trial-test")
            change(action="correct", ref=item["ref"], version=item["version"], text="Already sent")
            assert worker.tick()
            assert feed()["history"][0]["trigger_kind"] == "correction"
            change(action="replay", job=feed()["history"][0]["id"])
            assert worker.tick()
            assert feed()["history"][0]["replay"]
            exercise_recovery(owner, tid, arrival, card, change, feed)
            project_brief_trials.control(owner, tid, "stop")
            assert not worker.tick()
    finally:
        project_brief_trials.control(owner, tid, "delete")


def exercise_review_queue(cur, tid):
    """Old bootstrap work must yield to arrivals while still making progress."""
    import proactive
    import proactive_worker as worker

    trial = {"trial_id": tid, "state": {}}
    cur.execute(
        """UPDATE proactive_jobs SET due=now()-interval '1 day' WHERE trial_id=%s
           AND ref='task:trial-test' AND trigger_kind='initial'""",
        (tid,),
    )
    proactive.enqueue(cur, tid, "task:trial-test", "arrival")
    for streak in range(1, worker.CURRENT_BURST + 1):
        job = worker.next_review(cur, trial)
        assert job["trigger_kind"] == "arrival"
        worker.record_turn(cur, trial, job)
        cur.execute("SELECT state FROM project_brief_trials WHERE trial_id=%s", (tid,))
        trial["state"] = cur.fetchone()["state"]
        assert trial["state"]["current_reviews"] == streak
    assert worker.next_review(cur, trial)["trigger_kind"] == "initial"
    cur.execute(
        """INSERT INTO proactive_jobs(trial_id,trigger_kind,attempts,result,finished_at,withheld)
        SELECT %s,'write',3,'{"stage":"write","error":"test"}'::jsonb,now(),hidden
        FROM (VALUES (true),(false)) AS f(hidden)""",
        (tid,),
    )
    counts = proactive.summary(cur, tid)
    assert counts["failed"] == 1 and counts["writing"] == {"failed": 1}
    assert len(counts["issues"]) == 1 and counts["issues"][0]["n"] == 1
    assert counts["pending"] == sum(group["due"] for group in counts["backlog"]) == 2


def exercise_recovery(owner, tid, arrival, card, change, feed):
    """Simulate a legacy trial losing a grant while it has a pending review."""
    from fastapi import HTTPException
    from psycopg.types.json import Jsonb

    import db
    import proactive
    import proactive_worker as worker

    packet = arrival["incoming"]
    node = packet["node_id"]
    ref = card["ref"]
    pin = {"ref": packet["ref"], "text": "Hidden sample"}
    with proactive.session(owner) as cur:
        cur.execute(
            """UPDATE proactive_work SET pinned=true,body='Private edit',input_refs=NULL,basis=%s
               WHERE trial_id=%s AND id=%s""",
            (Jsonb([pin]), tid, card["id"]),
        )
        cur.execute(
            """UPDATE proactive_subjects SET note=note||%s,note_refs=NULL WHERE trial_id=%s AND ref=%s""",
            (Jsonb({"text": "Private note", "basis": [pin]}), tid, ref),
        )
        proactive.enqueue(cur, tid, ref, "write", {"request": {"evidence": [pin]}})
        proactive.enqueue(cur, tid, ref, "manual")
    with db.get_conn() as conn:
        grant = conn.execute(
            "DELETE FROM graph_read_grants WHERE node_id=%s RETURNING audience_scope", (node,)
        ).fetchone()["audience_scope"]
        conn.commit()
    try:
        # A page read repairs the existing trial and schedules no duplicate work.
        for _ in range(2):
            page = feed()
            assert page["counts"]["withheld"] == 1
            assert page["counts"]["pending"] == 1
            assert all(x["id"] != arrival["id"] for x in page["history"])
            assert any(x["kind"] == "monitor" for x in page["work"])
            item = next(x for x in page["subjects"] if x["ref"] == ref)
            assert "text" not in item["note"] and item["correction"] == "Already sent"
        try:
            change(action="replay", job=arrival["id"])
            raise AssertionError("Replayed blocked context")
        except HTTPException as exc:
            assert exc.status_code == 409
        with proactive.session(owner) as cur:
            cur.execute(
                "SELECT pinned,body FROM proactive_work WHERE id=%s AND withheld", (card["id"],)
            )
            assert cur.fetchone() == {"pinned": True, "body": "Private edit"}
            cur.execute(
                "SELECT withheld_reason FROM project_brief_inputs WHERE trial_id=%s AND node_id=%s",
                (tid, node),
            )
            assert cur.fetchone()["withheld_reason"] == "source_access"
        assert worker.tick()
        assert feed()["history"][0]["trigger_kind"] == "manual"
        assert feed()["counts"]["failed"] == 0
    finally:
        with db.get_conn() as conn:
            conn.execute("INSERT INTO graph_read_grants VALUES(%s,%s)", (node, grant))
            conn.commit()

    # Withdraw access to the underlying record between inference and publish.
    with proactive.session(owner) as cur:
        proactive.recovery.remember(cur, tid, [packet])
        proactive.enqueue(cur, tid, ref, "manual")
        cur.execute(
            "SELECT object_id FROM graph_structure WHERE basis_id=%s AND predicate='SOURCE_RECORD'",
            (node,),
        )
        dependency = cur.fetchone()["object_id"]
    grants = []

    def revoke_during_review(t, j):
        assert j["ref"] == ref and t["trial_id"] == tid
        with db.get_conn() as conn:
            grants.extend(
                conn.execute(
                    "DELETE FROM graph_read_grants WHERE node_id=%s RETURNING audience_scope",
                    (dependency,),
                ).fetchall()
            )
            conn.commit()
        return {"skip": True, "reason": "Stale result"}

    try:
        with patch.object(worker, "run", side_effect=revoke_during_review):
            assert worker.tick()
        assert grants
        with proactive.session(owner) as cur:
            cur.execute(
                "SELECT withheld_reason,withheld_dependency FROM project_brief_inputs WHERE trial_id=%s AND node_id=%s",
                (tid, node),
            )
            assert cur.fetchone() == {
                "withheld_reason": "dependency_access",
                "withheld_dependency": dependency,
            }
        assert all((j["result"] or {}).get("reason") != "Stale result" for j in feed()["history"])
        assert worker.tick()
        assert feed()["counts"]["failed"] == 0
    finally:
        with db.get_conn() as conn:
            for g in grants:
                conn.execute(
                    "INSERT INTO graph_read_grants VALUES(%s,%s)", (dependency, g["audience_scope"])
                )
            conn.commit()

    # Context-only turns have no source_id. An old arrival can still point
    # to one after its origin is gone. Recover without opening the page.
    with proactive.session(owner) as cur:
        missing = {"node_id": -1, "ref": "context:missing", "context_only": True}
        proactive.recovery.remember(cur, tid, [missing])
        proactive.enqueue(cur, tid, ref, "arrival", {"context": [missing]})
        proactive.enqueue(cur, tid, ref, "write", {"request": {"evidence": [missing]}})
    with patch.object(worker.model, "write") as writer:
        assert worker.tick()
        writer.assert_not_called()
    page = feed()
    assert page["counts"]["pending"] == 1
    assert page["counts"]["failed"] == 0
    assert worker.tick()
    assert feed()["counts"]["pending"] == 0

    # A missing canonical subject uses a different visibility check.
    with proactive.session(owner) as cur:
        cur.execute(
            """INSERT INTO proactive_subjects(trial_id,ref,record)
               VALUES(%s,'task:missing','{"kind":"task","title":"Missing item"}')""",
            (tid,),
        )
    page = feed()
    assert all(x["ref"] != "task:missing" for x in page["subjects"])
    assert any(x["kind"] == "monitor" for x in page["work"])
