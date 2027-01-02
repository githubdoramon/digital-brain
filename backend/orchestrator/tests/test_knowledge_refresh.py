"""Fresh inputs and live access are required even for repeated reads."""

from contextlib import nullcontext
from unittest.mock import Mock

import pytest

import knowledge
import summary_reuse as reuse


def test_reuse_expires_from_first_generation_and_tracks_published_revision(monkeypatch):
    monkeypatch.setattr(reuse, "_recent", reuse.OrderedDict())
    clock = Mock(return_value=100)
    monkeypatch.setattr(reuse, "time", Mock(monotonic=clock))
    row = {"user_email": "one", "subject_node": 10, "version": 3, "rendered_version": 2}
    facts = [{"statement": "A fact"}]
    pins = [("fact", 6, 7, "old")]
    digest = reuse.fingerprint(facts, pins, "short")
    reuse.published(row, digest, "brief", reused=False)
    assert reuse.lookup(row, digest) is None
    row.update(version=4, rendered_version=3)
    assert reuse.lookup(row, digest) == "brief"
    assert reuse.lookup({**row, "user_email": "two"}, digest) is None
    assert reuse.lookup({**row, "subject_node": 11}, digest) is None
    assert reuse.lookup(row, reuse.fingerprint(facts, pins, "long")) is None
    assert reuse.lookup(row, reuse.fingerprint(facts, [("fact", 6, 8, "old")], "short")) is None
    assert reuse.lookup(row, reuse.fingerprint([{"statement": "Changed"}], pins, "short")) is None
    assert (
        reuse.lookup(row, reuse.fingerprint(facts, [("fact", 6, 7, "fresh")], "short")) == "brief"
    )
    clock.return_value = 999
    reuse.published(row, digest, "brief", reused=True)
    row.update(version=5, rendered_version=4)
    assert reuse.lookup(row, digest) == "brief"
    clock.return_value = 1001
    assert reuse.lookup(row, digest) is None


@pytest.mark.parametrize("fail", [False, True])
def test_personal_timing_is_content_free_and_preserves_errors(monkeypatch, fail):
    cur, conn, logger = Mock(), Mock(), Mock()
    conn.cursor.return_value = nullcontext(cur)
    cur.fetchall.return_value = [
        {"qualifiers": {"statement": "private result"}, "knowledge_id": "private id"}
    ]
    if fail:
        cur.execute.side_effect = ValueError("private diagnostic")
    monkeypatch.setattr(
        knowledge, "time", Mock(perf_counter=Mock(side_effect=[0, 0.01, 0.02, 0.03, 0.5, 0.51]))
    )
    monkeypatch.setattr(knowledge, "get_runtime_logger", lambda *_: logger)
    monkeypatch.setattr(knowledge, "vector_for", lambda *_: [1, 2])
    monkeypatch.setattr(knowledge, "get_conn", lambda **_: nullcontext(conn))
    monkeypatch.setattr(knowledge.graph_knowledge, "bind", lambda *_: None)
    if fail:
        with pytest.raises(ValueError, match="private diagnostic"):
            knowledge.personal_matches("private owner", "private query")
    else:
        assert (
            knowledge.personal_matches("private owner", "private query")[0]["statement"]
            == "private result"
        )
    fmt, *args = logger.info.call_args.args
    line = fmt % tuple(args)
    assert "private" not in line
    assert "embedding_ms=10 connect_ms=10 bind_ms=10 query_ms=470" in line
    assert ("status=failed stage=query" if fail else "status=ok stage=fetch") in line


def test_locked_summary_rechecks_current_basis_before_publishing(monkeypatch):
    from unittest.mock import MagicMock

    import knowledge_jobs as jobs
    import user_rules

    monkeypatch.setattr(reuse, "_recent", reuse.OrderedDict())
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = {
        "user_email": "one",
        "subject_ref": "self",
        "subject_node": 1,
        "version": 2,
        "rendered_version": 1,
        "read_snapshot": "1:2:",
        "repeat_15m": False,
        "history_dirty": False,
    }
    monkeypatch.setattr(jobs, "get_conn", lambda: nullcontext(conn))
    monkeypatch.setattr(jobs.llm_admission, "provider_paused", lambda: False)
    monkeypatch.setattr(jobs, "_heartbeat", lambda *a, **k: nullcontext())
    monkeypatch.setattr(jobs.db, "GRAPH_TASK_SCHEMA", True)
    monkeypatch.setattr(jobs.graph_knowledge, "bind", Mock())
    monkeypatch.setattr(user_rules, "get_rules_context", Mock(return_value=None))
    monkeypatch.setattr(jobs.knowledge_prose, "clean_rows", lambda c, u, rows, **k: rows)
    fact = {
        "statement": "Fact",
        "inferred": False,
        "status": "current",
        "knowledge_id": "fact",
        "assertion_id": 6,
        "graph_version": 7,
        "graph_manifest": "first",
    }
    monkeypatch.setattr(knowledge, "list_items", Mock(return_value=[fact]))
    generate = Mock(return_value={"summary": "Brief"})
    monkeypatch.setattr(jobs, "_summary_response", generate)
    validate = Mock(side_effect=[jobs.LockNotAvailable(), None])
    monkeypatch.setattr(jobs.graph_knowledge, "validate_summary_basis", validate)
    pin = Mock()
    monkeypatch.setattr(jobs.graph_knowledge, "pin_summary", pin)

    assert jobs.summarize_once(["one"])
    assert cur.execute.call_args.args[1][:2] == ("summary_lock_busy", 10)
    assert any("lock_timeout" in c.args[0] for c in cur.execute.call_args_list)
    assert not any("SET summary=" in c.args[0] for c in cur.execute.call_args_list)
    pin.assert_not_called()
    fact["graph_manifest"] = "fresh"
    assert jobs.summarize_once(["one"])
    generate.assert_called_once()
    assert validate.call_count == 2
    assert validate.call_args.args[1] == pin.call_args.args[2] == [("fact", 6, 7, "fresh")]


def test_summary_contended_input_yields_without_validating_partial_manifest(monkeypatch):
    import graph_knowledge as graph

    execute = Mock()
    monkeypatch.setattr(graph.learning_activity, "execute", execute)
    pins = [("a", 3, 1, [[3, 1], [1, 2]]), ("b", 1, 2, [[1, 2]])]
    execute.return_value.fetchone.return_value = {"present": 2, "claimed": 1}
    with pytest.raises(graph.LockNotAvailable):
        graph.validate_summary_basis(Mock(), pins)
    assert execute.call_count == 1
    _, stage, statement, params = execute.call_args.args
    assert stage == "summary_claim_basis" and params == ([1, 3],)
    assert "ORDER BY n.node_id FOR SHARE OF n SKIP LOCKED" in statement
    execute.return_value.fetchone.return_value = {"present": 1, "claimed": 1}
    with pytest.raises(graph.SummaryBasisChanged):
        graph.validate_summary_basis(Mock(), pins)
    execute.return_value.fetchone.side_effect = [{"present": 2, "claimed": 2}, {"valid": False}]
    with pytest.raises(graph.SummaryBasisChanged):
        graph.validate_summary_basis(Mock(), pins)
    assert "graph_validate_packet" in execute.call_args.args[2]
