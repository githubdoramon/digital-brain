"""Process-local admission and provider cooldown shared by all LLM transports.

Prepared learning requests may wait briefly in memory for their first turn.
Other background calls fail fast into durable job deferral. Foreground calls retain normal transport retries. A bounded
background reservation prevents continuous foreground traffic from starving history.
"""

import inspect
import math
import os
import random
import threading
import time
from collections import Counter
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps

from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)
_BACKGROUND = ContextVar("llm_background", default=False)
_SESSION = ContextVar("llm_background_session", default=None)
_OPTIONAL_REQUESTS = ContextVar("llm_optional_requests", default=None)
_LOCK = threading.RLock()
_AVAILABLE = threading.Condition(_LOCK)
_STATES = {}
RESERVATION_SECONDS = 300


class BackgroundDeferred(RuntimeError):
    def __init__(self, reason, delay=5):
        super().__init__(reason)
        self.reason = reason
        self.delay = max(1, math.ceil(delay))


@dataclass
class _State:
    foreground: int = 0
    foreground_turns: int = 0
    background: bool = False
    holding_lane: str | None = None
    denials: Counter = field(default_factory=Counter)
    failures: int = 0
    cooldown_until: float = 0
    last_background: float = field(default_factory=lambda: time.monotonic())
    waiting: dict = field(default_factory=dict)

    measured_at: float = field(default_factory=lambda: time.monotonic())
    active_requests: Counter = field(default_factory=Counter)
    seconds: Counter = field(default_factory=Counter)

    def account(self, now):
        elapsed = max(0, now - self.measured_at)
        if not self.active_requests:
            self.seconds["idle"] += elapsed
            # Partition idle seconds by what the admission gate was doing.
            # Queue totals themselves overlap both idle and active requests.
            start = self.measured_at
            if self.holding_lane:
                self.seconds["idle.held." + self.holding_lane] += elapsed
            else:
                until = max(self.cooldown_until, self.last_background + RESERVATION_SECONDS
                            if self.foreground_turns else 0)
                blocked = min(elapsed, max(0, until - start))
                self.seconds["idle.priority_or_cooldown"] += blocked
                start += blocked
                for lane, deadline in self.waiting.items():
                    duration = max(0, min(deadline, now) - start)
                    if duration:
                        self.seconds["idle.head." + lane] += duration
                        start += duration
                self.seconds["idle.no_queue"] += max(0, now - start)
        for lane, count in self.active_requests.items():
            self.seconds["request." + lane] += count * elapsed
        for lane, deadline in self.waiting.items():
            self.seconds["queued." + lane] += max(0, min(deadline, now) - self.measured_at)
        self.measured_at = now

    @property
    def deferred(self):
        return self.denials.total()


def is_background():
    return _BACKGROUND.get()


@contextmanager
def foreground_work(endpoint=None):
    """Reserve priority across routing, tool work and successive model rounds."""
    if is_background():
        yield
        return
    with _LOCK:
        state = _state(endpoint or os.getenv("LLM_BASE_URL", ""))
        state.account(time.monotonic())
        state.foreground_turns += 1
    try:
        yield
    finally:
        with _LOCK:
            state.account(time.monotonic())
            state.foreground_turns -= 1


def interactive_request(function):
    if inspect.isasyncgenfunction(function):
        @wraps(function)
        async def stream(*args, **kwargs):
            with foreground_work():
                iterator = function(*args, **kwargs)
                try:
                    async for event in iterator:
                        yield event
                finally:
                    await iterator.aclose()
        return stream

    @wraps(function)
    async def call(*args, **kwargs):
        with foreground_work():
            return await function(*args, **kwargs)
    return call


@contextmanager
def background_work(lane="background", *, poll_seconds=0, before_request=None, prepared_wait=0, stop=None):
    token = _BACKGROUND.set(True)
    session = {
        "lane": lane,
        "held": None,
        "ready": None,
        "deferred": None,
        "request_lock": threading.RLock(),
        "endpoint": os.getenv("LLM_BASE_URL", ""),
        "foreground_reservation": False,
        # Keep a live worker's FIFO position across polls, including scheduler
        # jitter and one missed poll. Stopped workers must still expire.
        "waiter_seconds": max(60, 3 * poll_seconds),
        "before_request": before_request,
        "prepared_wait": prepared_wait,
        "stop": stop,
        "started": time.monotonic(),
    }
    session_token = _SESSION.set(session)
    try:
        yield
    finally:
        with _LOCK:
            if session["held"] is not None:
                session["held"].account(time.monotonic())
                session["held"].background = False
                session["held"].holding_lane = None
                session["held"].waiting.pop(lane, None)
            elif session["prepared_wait"] or (session["ready"] is not False and not session["deferred"]):
                state = _state(session["endpoint"])
                state.account(time.monotonic())
                state.waiting.pop(lane, None)
            _AVAILABLE.notify_all()
        _SESSION.reset(session_token)
        _BACKGROUND.reset(token)
        if timing := session.get("timing"):
            logger.info("[learning] prepared_request lane=%s prepare_ms=%.0f queue_ms=%.0f",
                        lane, timing[0] * 1000, timing[1] * 1000)


def provider_paused():
    """Skip housekeeping during cooldown or interactive priority without queuing."""
    session = _SESSION.get()
    if not session:
        return False
    with _LOCK:
        state = _state(session["endpoint"])
        now = time.monotonic()
        return state.cooldown_until > now or (
            bool(state.foreground or state.foreground_turns)
            and now - state.last_background < RESERVATION_SECONDS
        )


def wait_for_poll(stop, lane, interval):
    """Wake a queued worker promptly without repeatedly hitting PostgreSQL."""
    endpoint = os.getenv("LLM_BASE_URL", "").rstrip("/")
    deadline = time.monotonic() + interval
    while (remaining := deadline - time.monotonic()) > 0:
        with _LOCK:
            state = _STATES.get(endpoint)
            now = time.monotonic()
            if state is not None:
                _expire_waiters(state, now)
            queued = state is not None and lane in state.waiting
            if queued and not _blocked(state, now, lane):
                return
        if stop.wait(min(remaining, 0.25) if queued else remaining):
            return


def still_waiting():
    """Recheck a previously blocked lane without registering idle workers."""
    session = _SESSION.get()
    with _LOCK:
        if not session or session["lane"] not in _state(session["endpoint"]).waiting:
            return False
    return not background_ready()


def release_after_inference():
    """Let another lane infer while this worker validates and commits."""
    session = _SESSION.get()
    with _LOCK:
        if session and (state := session["held"]) is not None:
            state.account(time.monotonic())
            state.background = False
            state.holding_lane = None
            session["held"] = None
            _AVAILABLE.notify_all()


def current_deferral():
    session = _SESSION.get()
    return session.get("deferred") if session else None


@contextmanager
def optional_background_requests():
    """Keep a deferral local to a stage that can finish with a fallback."""
    stage = {"deferral": None}
    token = _OPTIONAL_REQUESTS.set(stage)
    try:
        yield stage
    finally:
        _OPTIONAL_REQUESTS.reset(token)


def _record_deferral(exc):
    optional = _OPTIONAL_REQUESTS.get()
    if optional is not None:
        optional["deferral"] = exc
        return exc
    session = _SESSION.get()
    if session is not None:
        session["deferred"] = exc
    return exc


def _state(endpoint):
    return _STATES.setdefault(endpoint.rstrip("/"), _State())


def _expire_waiters(state, now):
    stale = [name for name, deadline in state.waiting.items() if deadline <= now]
    if stale:
        state.account(now)
        for name in stale:
            state.waiting.pop(name)


def _register(state, lane, now):
    state.account(now)
    _expire_waiters(state, now)
    session = _SESSION.get()
    lifetime = session["waiter_seconds"] if session else 60
    # Replacing a value retains insertion order: refreshing must not requeue it.
    state.waiting[lane] = now + lifetime


def _blocked(state, now, lane):
    if state.cooldown_until > now:
        return BackgroundDeferred("provider_cooldown", state.cooldown_until - now)
    if state.background:
        return BackgroundDeferred("background_busy")
    if state.waiting and next(iter(state.waiting)) != lane:
        return BackgroundDeferred("background_turn")
    if (state.foreground or state.foreground_turns) and now - state.last_background < RESERVATION_SECONDS:
        return BackgroundDeferred("foreground_priority")
    return None


def background_ready(*, raise_if_blocked=False):
    session = _SESSION.get()
    if session is None:
        return True
    with _LOCK:
        state = _state(session["endpoint"])
        now = time.monotonic()
        _register(state, session["lane"], now)
        blocked = _blocked(state, now, session["lane"])
        session["ready"] = blocked is None
        if blocked:
            state.denials[(session["lane"], blocked.reason)] += 1
            if raise_if_blocked:
                raise _record_deferral(blocked)
        return session["ready"]


def _prepared_turn(state, session, lane):
    # The caller holds _LOCK. Wait only after building the physical request,
    # releasing the lock during each wait. Recheck FIFO and priority atomically.
    start = time.monotonic()
    deadline = start + session["prepared_wait"]
    while True:
        now = time.monotonic()
        if session["stop"] is not None and session["stop"].is_set():
            return BackgroundDeferred("worker_stopping", 1)
        _register(state, lane, now)
        blocked = _blocked(state, now, lane)
        remaining = deadline - now
        if not blocked or blocked.reason not in {"background_busy", "background_turn"} or remaining <= 0:
            session["timing"] = (start - session["started"], now - start)
            return blocked
        _AVAILABLE.wait(min(remaining, 0.25))


@contextmanager
def request_slot(endpoint):
    optional = _OPTIONAL_REQUESTS.get()
    if optional is not None and optional["deferral"] is not None:
        raise optional["deferral"]
    background = is_background()
    session = _SESSION.get()
    if session and session["before_request"]:
        session["before_request"]()
    with _LOCK:
        state = _state(endpoint)
        if background and (session is None or session["held"] is not state):
            lane = session["lane"] if session else "background"
            if session and session["prepared_wait"] and optional is None:
                session["endpoint"] = endpoint
                blocked = _prepared_turn(state, session, lane)
            else:
                _register(state, lane, time.monotonic())
                blocked = _blocked(state, time.monotonic(), lane)
            if blocked:
                state.denials[(lane, blocked.reason)] += 1
                if optional is not None or (session and session["prepared_wait"]):
                    state.waiting.pop(lane, None)
                raise _record_deferral(blocked)
            if session is not None:
                session["foreground_reservation"] = bool(state.foreground or state.foreground_turns)
            state.background = True
            state.holding_lane = lane
            state.last_background = time.monotonic()
            state.waiting.pop(lane, None)
            if session is not None:
                session["held"] = state
                session["endpoint"] = endpoint
        elif background and state.cooldown_until > time.monotonic():
            state.denials[(session["lane"], "provider_cooldown")] += 1
            raise _record_deferral(
                BackgroundDeferred("provider_cooldown", state.cooldown_until - time.monotonic())
            )
        elif background and not session.get("foreground_reservation") and (state.foreground or state.foreground_turns) and time.monotonic() - state.last_background < RESERVATION_SECONDS:
            # Owning a workflow slot does not authorize starting another phase
            # in front of an interactive turn that arrived in the meantime.
            state.denials[(session["lane"], "foreground_priority")] += 1
            raise _record_deferral(BackgroundDeferred("foreground_priority"))
        elif not background:
            state.foreground += 1
        request_lane = (session["lane"] if session else "background") if background else "interactive"
        state.account(time.monotonic())
        state.active_requests[request_lane] += 1
    try:
        yield
    except Exception as exc:
        from llm_policy import failure_code

        if failure_code(exc) in {"model_unavailable", "model_timeout", "model_rate_limited"}:
            with _LOCK:
                state.failures += 1
                delay = min(300, 30 * 2 ** min(state.failures - 1, 4) * random.uniform(0.9, 1.1))
                state.cooldown_until = time.monotonic() + delay
            logger.warning(
                "[llm_admission] provider_cooldown failures=%d delay_s=%d",
                state.failures,
                math.ceil(delay),
            )
            if background:
                raise _record_deferral(BackgroundDeferred("provider_unavailable", delay)) from exc
        raise
    else:
        with _LOCK:
            state.failures = 0
            state.cooldown_until = 0
    finally:
        with _LOCK:
            state.account(time.monotonic())
            state.active_requests[request_lane] -= 1
            if not state.active_requests[request_lane]:
                del state.active_requests[request_lane]
            if background and session is None:
                state.background = False
                state.holding_lane = None
            elif not background:
                state.foreground -= 1


def admitted(endpoint):
    """Wrap a synchronous physical request; endpoint resolution remains transport-owned."""

    def decorate(function):
        @wraps(function)
        def call(*args, **kwargs):
            session = _SESSION.get()
            lock = session["request_lock"] if session else nullcontext()
            with lock, request_slot(endpoint()):
                return function(*args, **kwargs)

        return call

    return decorate


def drain_utilization():
    with _LOCK:
        result = []
        for state in _STATES.values():
            state.account(time.monotonic())
            result.append({key: round(value, 2) for key, value in state.seconds.items()})
            state.seconds.clear()
        return result


def status():
    with _LOCK:
        now = time.monotonic()
        return [
            {
                "foreground": s.foreground,
                "foreground_turns": s.foreground_turns,
                "background": s.background,
                "cooldown_seconds": max(0, math.ceil(s.cooldown_until - now)),
                "failure_streak": s.failures,
                "deferred": s.deferred,
                "waiting_lanes": sum(deadline > now for deadline in s.waiting.values()),
                "waiting_order": [lane for lane, deadline in s.waiting.items() if deadline > now],
                "holding_lane": s.holding_lane,
                "denials_since_start": {f"{lane}.{reason}": count for (lane, reason), count in s.denials.items()},
            }
            for s in _STATES.values()
        ]
