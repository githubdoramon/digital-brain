"""Provider backpressure without sleeps, lost retries, or foreground starvation."""

import asyncio
import threading
from unittest.mock import MagicMock

import pytest
import requests

import llm_admission as gate
import llm_helpers

ENDPOINT = "https://models.example.test/v1"


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", ENDPOINT)
    monkeypatch.setenv("LLM_CHAT_MODEL_FAST", "fast-test")
    monkeypatch.setenv("LLM_CHAT_MODEL_SMART", "smart-test")


def test_one_background_workflow_keeps_slot_across_phases_and_rotates_waiters():
    with gate.background_work("knowledge"):
        assert gate.background_ready()
        with gate.request_slot(ENDPOINT):
            assert gate.status()[0]["background"]
        # Request completion does not give away partially extracted candidates.
        with gate.background_work("summaries"):
            assert not gate.background_ready()
        state = gate.status()[0]
        assert state["holding_lane"] == "knowledge"
        assert state["waiting_order"] == ["summaries"]
        assert state["denials_since_start"] == {"summaries.background_busy": 1}
        with gate.request_slot(ENDPOINT):
            pass
    with gate.background_work("knowledge"):
        assert not gate.background_ready()  # The waiting summary gets the next turn.
    with gate.background_work("summaries"):
        assert gate.background_ready()
        with gate.request_slot(ENDPOINT):
            pass
    with gate.background_work("knowledge"):
        assert gate.background_ready()
    state = gate.status()[0]
    assert state["holding_lane"] is None and not state["background"]
    assert state["denials_since_start"]["knowledge.background_turn"] == 1


def test_foreground_has_priority_and_history_gets_bounded_reservation(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.request_slot(ENDPOINT):
        with gate.background_work("knowledge"):
            assert not gate.background_ready()
        clock[0] += gate.RESERVATION_SECONDS + 1
        with gate.background_work("knowledge"):
            assert gate.background_ready()
            with gate.request_slot(ENDPOINT):
                assert gate.status()[0]["foreground"] == 1
                assert gate.status()[0]["background"]
    assert gate.status()[0]["foreground"] == 0


def test_background_503_has_one_transport_attempt_then_one_recovery_probe(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gate.random, "uniform", lambda *a: 1)
    response = requests.Response()
    response.status_code = 503
    response._content = b'{"error":"temporarily unavailable"}'
    post = MagicMock(return_value=response)
    monkeypatch.setattr(llm_helpers.requests, "post", post)
    sleep = MagicMock()
    monkeypatch.setattr(llm_helpers.time, "sleep", sleep)
    payload = {"model": "smart-test", "messages": []}
    with gate.background_work("knowledge"):
        with pytest.raises(gate.BackgroundDeferred) as error:
            llm_helpers._post_chat_completion(payload, sensitive_payload=True)
    assert error.value.delay == 30 and post.call_count == 1
    sleep.assert_not_called()
    with gate.background_work("summaries"):
        assert not gate.background_ready()
    assert gate.status()[0]["cooldown_seconds"] == 30
    clock[0] += 31
    with gate.background_work("summaries"):
        assert gate.background_ready()
        with gate.request_slot(ENDPOINT):
            with gate.background_work("knowledge"):
                assert not gate.background_ready()
    assert gate.status()[0]["failure_streak"] == 0


def test_foreground_retains_normal_retry_behavior(monkeypatch):
    bad = requests.Response()
    bad.status_code = 503
    good = MagicMock(status_code=200, json=lambda: {"choices": []})
    post = MagicMock(side_effect=[bad, good])
    monkeypatch.setattr(llm_helpers.requests, "post", post)
    monkeypatch.setattr(llm_helpers.time, "sleep", lambda _: None)
    assert llm_helpers._post_chat_completion({"model": "smart-test", "messages": []}) == {
        "choices": []
    }
    assert post.call_count == 2


def test_foreground_failure_cools_background_and_foreground_success_reopens(monkeypatch):
    monkeypatch.setattr(gate.random, "uniform", lambda *a: 1)
    with pytest.raises(requests.Timeout), gate.request_slot(ENDPOINT):
        raise requests.Timeout()
    with gate.background_work("knowledge"):
        assert not gate.background_ready()
    with gate.request_slot(ENDPOINT):
        pass  # A successful interactive request is also a health signal.
    with gate.background_work("knowledge"):
        assert gate.background_ready()


@pytest.mark.asyncio
@pytest.mark.parametrize("cross_context", [False, True])
async def test_async_stream_releases_foreground_admission_on_close(monkeypatch, cross_context):
    response = MagicMock(status_code=200)

    async def lines():
        yield 'data: {"choices": []}'
        await asyncio.Event().wait()

    response.aiter_lines = lines
    from unittest.mock import AsyncMock

    client = MagicMock()
    client.stream.return_value.__aenter__ = AsyncMock(return_value=response)
    client.stream.return_value.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=client)
    factory.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(llm_helpers.httpx, "AsyncClient", factory)
    monkeypatch.setattr(llm_helpers, "_prepare_chat_request", lambda payload, *args: payload)
    stream = llm_helpers.stream_llm_chat([{"role": "user", "content": "Synthetic request"}])
    if cross_context:
        await asyncio.create_task(stream.__anext__())
    else:
        await stream.__anext__()
    assert gate.status()[0]["foreground"] == 1
    await stream.aclose()
    assert gate.status()[0]["foreground"] == 0


def test_stale_waiting_lane_cannot_block_live_workers(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.request_slot(ENDPOINT):
        with gate.background_work("stopped-worker"):
            assert not gate.background_ready()
    clock[0] += 61
    with gate.background_work("knowledge"):
        assert gate.background_ready()


def test_stopped_slow_worker_expires_without_losing_live_pollers(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.background_work("active"):
        with gate.request_slot(ENDPOINT):
            with gate.background_work("stopped-briefing", poll_seconds=60):
                assert not gate.background_ready()
            for offset in (30, 60.2, 90, 120.4, 150, 181):
                clock[0] = 1000 + offset
                with gate.background_work("knowledge", poll_seconds=2):
                    assert not gate.background_ready()
    # The stopped lane expires, but the regularly polled lane keeps its turn.
    with gate.background_work("knowledge", poll_seconds=2):
        assert gate.background_ready()
        with gate.request_slot(ENDPOINT):
            pass


def test_simultaneous_threads_admit_exactly_one_background_workflow():
    start = threading.Barrier(9)
    admitted = threading.Event()
    release = threading.Event()
    rejected_all = threading.Event()
    outcomes = []
    lock = threading.Lock()

    def worker(index):
        start.wait(timeout=3)
        with gate.background_work(f"lane-{index}"):
            try:
                with gate.request_slot(ENDPOINT):
                    admitted.set()
                    assert release.wait(3)
                    with lock:
                        outcomes.append("admitted")
            except gate.BackgroundDeferred:
                with lock:
                    outcomes.append("deferred")
                    if outcomes.count("deferred") == 7:
                        rejected_all.set()

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    try:
        start.wait(timeout=3)
        assert admitted.wait(3) and rejected_all.wait(3)
        assert gate.status()[0]["background"]
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=3)
    assert outcomes.count("admitted") == 1 and outcomes.count("deferred") == 7
    assert not gate.status()[0]["background"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_sync_stream_closes_provider_connection_before_releasing_admission(
    monkeypatch, interrupted
):
    response = MagicMock(status_code=200)
    if interrupted:
        response.iter_lines.side_effect = requests.Timeout("synthetic stream timeout")
    else:
        response.iter_lines.return_value = iter(['data: {"choices":[{"delta":{"content":"OK"}}]}'])
    monkeypatch.setattr(llm_helpers.requests, "post", lambda *a, **k: response)
    payload = {"model": "smart-test", "messages": []}
    if interrupted:
        with pytest.raises(requests.Timeout):
            llm_helpers._post_chat_completion_stream(payload)
    else:
        assert (
            llm_helpers._post_chat_completion_stream(payload)["choices"][0]["message"]["content"]
            == "OK"
        )
    response.close.assert_called_once()
    assert gate.status()[0]["foreground"] == 0


def test_admitted_background_phase_yields_to_an_interactive_turn_between_model_calls():
    started, release = threading.Event(), threading.Event()

    def foreground():
        with gate.foreground_work(ENDPOINT):
            started.set()
            assert release.wait(2)

    with gate.background_work("knowledge"):
        with gate.request_slot(ENDPOINT):
            pass  # First phase completed before the interactive request arrived.
        thread = threading.Thread(target=foreground)
        thread.start()
        try:
            assert started.wait(2)
            state = gate._state(ENDPOINT)
            assert state.foreground_turns == 1 and state.foreground == 0
            with pytest.raises(gate.BackgroundDeferred, match="foreground_priority"):
                with gate.request_slot(ENDPOINT):
                    pytest.fail("A second background phase must not start")
        finally:
            release.set()
            thread.join(2)
    assert gate._state(ENDPOINT).foreground_turns == 0
    assert not gate._state(ENDPOINT).background


@pytest.mark.asyncio
async def test_interactive_priority_is_released_on_cancellation_and_stream_close():
    started = asyncio.Event()

    @gate.interactive_request
    async def waiting():
        started.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(waiting())
    await started.wait()
    assert gate._state(ENDPOINT).foreground_turns == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gate._state(ENDPOINT).foreground_turns == 0

    closed = []

    @gate.interactive_request
    async def stream():
        try:
            yield "partial"
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    iterator = stream()
    assert await iterator.__anext__() == "partial"
    assert gate._state(ENDPOINT).foreground_turns == 1
    await iterator.aclose()
    assert closed == [True]
    assert gate._state(ENDPOINT).foreground_turns == 0


def test_explicit_background_fairness_reservation_can_finish_its_phases(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.foreground_work(ENDPOINT):
        state = gate._state(ENDPOINT)
        clock[0] = state.last_background + gate.RESERVATION_SECONDS + 1
        with gate.background_work("reserved-history"):
            assert gate.background_ready()
            with gate.request_slot(ENDPOINT):
                pass
            with gate.request_slot(ENDPOINT):
                pass  # The bounded reservation covers the whole workflow.


def test_idle_worker_withdraws_and_finished_inference_releases_before_commit(monkeypatch):
    import async_jobs

    monkeypatch.setattr(gate, "_STATES", {})
    db = MagicMock()
    cursor = db.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(async_jobs, "get_conn", db)

    @async_jobs.background_worker("idle")
    def poll():
        return async_jobs.claim_due_job(job_type="fixture")

    with gate.background_work("extract"):
        with gate.request_slot(ENDPOINT):
            pass
        cursor.fetchone.return_value = {"job_id": "due"}
        assert not poll()
        assert "idle" in gate._state(ENDPOINT).waiting
        cursor.fetchone.return_value = None
        assert not poll()
        assert "idle" not in gate._state(ENDPOINT).waiting
        gate.release_after_inference()
        with gate.background_work("next"):
            assert gate.background_ready()


def test_request_and_queue_seconds_cross_sampling_boundary(monkeypatch):
    clock = [0]
    monkeypatch.setattr(gate, "_STATES", {})
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.request_slot(ENDPOINT):
        clock[0] = 2
        with gate.background_work("analysis"):
            assert not gate.background_ready()
        clock[0] = 5
        row, = gate.drain_utilization()
        assert row["request.interactive"] == 5 and row["queued.analysis"] == 3
        clock[0] = 6
    clock[0] = 8
    row, = gate.drain_utilization()
    assert row["request.interactive"] == 1 and row["idle"] == 2 and row["queued.analysis"] == 3


def test_queued_worker_wakes_on_release_before_database_poll(monkeypatch):
    monkeypatch.setattr(gate, "_STATES", {})
    stop = threading.Event()
    calls = []

    def release(delay):
        calls.append(delay)
        gate._state(ENDPOINT).background = False
        return len(calls) > 1

    monkeypatch.setattr(stop, "wait", release)
    with gate.background_work("analysis"):
        gate._state(ENDPOINT).background = True
        assert not gate.background_ready()
    gate.wait_for_poll(stop, "analysis", 10)
    assert calls == [0.25]


def test_preparation_does_not_reserve_fifo_and_ready_request_wakes(monkeypatch):
    monkeypatch.setattr(gate, "_STATES", {})
    prepared = threading.Event()
    queued = threading.Event()
    completed = threading.Event()
    wait = gate._AVAILABLE.wait

    def observe(timeout):
        queued.set()
        return wait(timeout)

    monkeypatch.setattr(gate._AVAILABLE, "wait", observe)

    def prepare():
        with gate.background_work("summaries", prepared_wait=5):
            prepared.set()
            assert start.wait(2)
            with gate.request_slot(ENDPOINT):
                completed.set()

    start = threading.Event()
    thread = threading.Thread(target=prepare)
    thread.start()
    assert prepared.wait(2)
    with gate.background_work("knowledge"):
        with gate.request_slot(ENDPOINT):
            start.set()
            assert queued.wait(2)
            assert gate.status()[0]["waiting_order"] == ["summaries"]
            assert not completed.is_set()
        gate.release_after_inference()
        assert completed.wait(2)
    thread.join(2)
    assert not thread.is_alive()
    assert not gate.status()[0]["waiting_order"]


def test_prepared_timeout_leaves_no_queue_entry(monkeypatch):
    monkeypatch.setattr(gate, "_STATES", {})
    with gate.background_work("other"), gate.request_slot(ENDPOINT):
        with gate.background_work("knowledge", prepared_wait=0.01):
            with pytest.raises(gate.BackgroundDeferred) as exc, gate.request_slot(ENDPOINT):
                pytest.fail("busy provider")
            assert exc.value.reason == "background_busy"
            assert not gate.status()[0]["waiting_order"]


def test_idle_time_distinguishes_workflow_gaps_and_queue_handoff(monkeypatch):
    clock = [0]
    monkeypatch.setattr(gate, "_STATES", {})
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.background_work("analysis"):
        with gate.request_slot(ENDPOINT):
            clock[0] = 4
        with gate.background_work("summaries"):
            assert not gate.background_ready()
        clock[0] = 7
        gate.release_after_inference()
        clock[0] = 9
        with gate.background_work("summaries"):
            assert gate.background_ready()
    clock[0] = 10
    row, = gate.drain_utilization()
    assert row["idle.held.analysis"] == 3
    assert row["idle.head.summaries"] == 2
    assert row["idle.no_queue"] == 1
    assert sum(v for k, v in row.items() if k.startswith("idle.")) == row["idle"] == 6


def test_wait_for_poll_unblocks_when_preceding_lane_expires(monkeypatch):
    clock = [0]
    monkeypatch.setattr(gate, "_STATES", {})
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])
    with gate.request_slot(ENDPOINT):
        with gate.background_work("gone"):
            assert not gate.background_ready()
        clock[0] = 59.9
        with gate.background_work("event_tag_jobs"):
            assert not gate.background_ready()
    stop = MagicMock()
    def advance(delay):
        clock[0] += delay
        return False
    stop.wait.side_effect = advance
    gate.wait_for_poll(stop, "event_tag_jobs", 30)
    stop.wait.assert_called_once_with(0.25)
