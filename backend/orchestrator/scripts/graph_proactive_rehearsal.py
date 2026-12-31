"""Offline cross-owner, clock, preparation and approval rehearsal on a disposable graph."""

from unittest.mock import patch


def exercise_proactive(owner, other):
    from fastapi import HTTPException

    import db
    import graph_tasks
    import proactive
    import proactive_model as model
    import proactive_worker as worker
    import project_brief_trials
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
        assert feed()["captured"]
        with proactive.session(owner) as cur:
            cur.execute(
                "UPDATE proactive_jobs SET due=now()+interval '1 hour' WHERE trial_id=%s AND ref<>'task:trial-test'",
                (tid,),
            )
        with (
            patch.object(model, "quick", return_value={"vote": "review", "confidence": 0.99}),
            patch.object(model, "muse") as muse,
        ):

            def plan(action):
                return model.Assessment(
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
                model.Artifact(text="Sample draft", evidence=[0]),
                plan("monitor"),
            ]
            assert worker.tick()
            assert worker.tick()
            assert feed()["work"][0]["body"] == "Sample draft"
            with proactive.session(owner) as cur:
                cur.execute(
                    "UPDATE proactive_subjects SET review_at=now() WHERE trial_id=%s AND ref='task:trial-test'",
                    (tid,),
                )
            assert worker.tick()
            w = feed()["work"][0]
            assert w["status"] == "proposed" and not w["search_at"]
            change(
                action="approve", work=w["id"], version=w["version"], text="reviewed public sample"
            )
            with patch.object(
                worker.news_feeds,
                "trial_search",
                return_value=[
                    {"url": "https://example.invalid/a", "title": "Sample", "summary": "Update"}
                ],
            ) as search:
                assert worker.tick()
                search.assert_called_once_with("reviewed public sample", monitor=True)
            assert feed()["work"][0]["search_at"]
            muse.side_effect = [
                model.Assessment(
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
            project_brief_trials.control(owner, tid, "stop")
            assert not worker.tick()
    finally:
        project_brief_trials.control(owner, tid, "delete")
