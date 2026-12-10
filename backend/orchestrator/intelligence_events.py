"""Owner-reviewed attendance drafts. Acceptance and the event write share a transaction."""

from datetime import datetime
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator

import graph_associations as graph_assoc
from events import normalize_event_types

ZONE = ZoneInfo("Europe/Lisbon")


class EventEdits(BaseModel):
    title: str = Field(min_length=1, max_length=250)
    summary: str = Field(default="", max_length=4000)
    start: datetime
    end: datetime | None = None
    place_id: str | None = None
    place_name: str = Field(default="", max_length=200)
    contact_ids: list[str] = Field(default_factory=list, max_length=100)
    tags: list[str] = Field(default_factory=list, max_length=50)
    types: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def valid_interval(self):
        self.title = self.title.strip()
        if not self.title:
            raise ValueError("An event needs a title")
        self.start = self.start if self.start.tzinfo else self.start.replace(tzinfo=ZONE)
        if self.end and not self.end.tzinfo:
            self.end = self.end.replace(tzinfo=ZONE)
        if self.end and self.end < self.start:
            raise ValueError("End must follow start")
        return self


def matching_event(cur, title, day, local_time=None):
    if not day:
        return None
    cur.execute(
        """SELECT id FROM events WHERE NOT is_cancelled AND lower(trim(title))=lower(trim(%s))
        AND start_date >= (%s::date::timestamp AT TIME ZONE %s)
        AND start_date < ((%s::date+1)::timestamp AT TIME ZONE %s)
        AND (%s::text IS NULL OR to_char(start_date AT TIME ZONE %s,'HH24:MI')=%s)
        ORDER BY start_date,id LIMIT 1""",
        (title, day, ZONE.key, day, ZONE.key, local_time, ZONE.key, local_time),
    )
    return cur.fetchone()


def save(cur, owner, ident, proposal, edits):
    if edits is None:
        return "event_details_required"
    local = edits.start.astimezone(ZONE)
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
        ("attendance:" + local.date().isoformat(),),
    )
    if matching_event(cur, edits.title, local.date(), local.strftime("%H:%M")):
        return "event_exists"
    if edits.place_id:
        cur.execute("SELECT 1 FROM places WHERE place_id=%s FOR SHARE", (edits.place_id,))
        if not cur.fetchone():
            return "related_item_changed"
    contacts = sorted(set(edits.contact_ids))
    if contacts:
        cur.execute(
            "SELECT contact_id FROM contacts WHERE contact_id=ANY(%s) FOR SHARE", (contacts,)
        )
        if len(cur.fetchall()) != len(contacts):
            return "related_item_changed"
    venue_column="" if graph_assoc.ENABLED else "place_id,"
    venue_parameter="" if graph_assoc.ENABLED else "%s,"
    cur.execute(
        f"""INSERT INTO events(id,start_date,end_date,title,summary,{venue_column}tags,types,raw)
        VALUES(%s,%s,%s,%s,%s,{venue_parameter}%s,%s,%s)""",
        (
            ident,
            edits.start,
            edits.end,
            edits.title,
            edits.summary,
            *((edits.place_id,) if not graph_assoc.ENABLED else ()),
            edits.tags,
            normalize_event_types(edits.types),
            Jsonb({"source": "confirmed_attendance", "where": edits.place_name}),
        ),
    )
    if graph_assoc.ENABLED:
        cur.execute("SELECT set_config('brain.graph_viewer',%s,true)",(owner,))
        cur.execute("SELECT graph_set_venue(%s,%s)",(ident,edits.place_id))
    if contacts and graph_assoc.ENABLED:
        for contact in contacts:
            graph_assoc.change(cur,"EVENT_CONTACT",ident,contact)
    elif contacts:
        cur.executemany(
            "INSERT INTO event_contacts(event_id,contact_id) VALUES(%s,%s)",
            [(ident, c) for c in contacts],
        )
    if project := proposal["payload"].get("project_id"):
        import projects

        projects.set_link(cur, owner, project, "event", ident, add=True)
    return None
