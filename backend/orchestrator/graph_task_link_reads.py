"""Names of the authoritative task association projections in this schema generation."""

import os

GRAPH = bool(
    (os.environ.get("BRAIN_GRAPH_SCHEMA") or os.environ.get("GRAPH_TASK_SCHEMA") or "").strip()
)
CONTACTS = "graph_todo_contacts" if GRAPH else "todo_contacts"
EVENTS = "graph_todo_events" if GRAPH else "todo_events"
PLACES = "graph_todo_places" if GRAPH else "todo_places"
