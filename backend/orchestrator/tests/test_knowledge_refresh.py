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
