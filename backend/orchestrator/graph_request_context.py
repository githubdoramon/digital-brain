"""Trusted request identity for legacy service helpers that open their own DB transactions."""

from contextlib import contextmanager
from contextvars import ContextVar

request_viewer = ContextVar("brain_graph_request_viewer", default=None)


class GraphRequestContext:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        token = request_viewer.set(None)
        try:
            await self.app(scope, receive, send)
        finally:
            request_viewer.reset(token)


@contextmanager
def as_viewer(owner):
    token = request_viewer.set(owner)
    try:
        yield
    finally:
        request_viewer.reset(token)
