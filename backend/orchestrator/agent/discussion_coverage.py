"""Track the original sources requested for discussion research across tool calls."""

from dataclasses import dataclass, field

CHANNELS = {"slack": "Slack", "teams": "Teams", "telegram": "Telegram", "whatsapp": "WhatsApp"}


@dataclass
class SourceCoverage:
    source: str
    searched: bool = False
    interrupted: bool = False
    candidate_id: str | None = None
    inspected: bool = False
    anchors: set[str] = field(default_factory=set)
    keyword_missed: bool = False
    browsed_without_hits: bool = False

    @property
    def label(self):
        if self.source == "event":
            return "meeting records"
        return f"{CHANNELS[self.source]} messages" if self.source in CHANNELS else "archived messages"

    def next_read(self):
        if self.source == "event":
            return (f"Call get_events with action='by_ids' and event_ids=['{self.candidate_id}']." if self.candidate_id
                    else "Find the requested meetings and read their details.")
        if self.candidate_id:
            return f"Call get_message with message_id='{self.candidate_id}'."
        scope = f" and provider='{self.source}'" if self.source in CHANNELS else ""
        return (f"Search sources=['message']{scope}. Use a short topic or browse a resolved contact "
                "or known chat within the relevant dates. Read the exchange around a hit.")

    def gap(self):
        if self.interrupted:
            return f"I couldn’t finish checking the {self.label}. There may be relevant material there."
        if self.candidate_id:
            return f"I found a possible match in the {self.label}, but couldn’t verify its context."
        if self.searched:
            return f"I couldn’t find a match in the {self.label} I searched. Other wording or dates may turn up more."
        return f"I couldn’t verify the {self.label} for this answer."


def discussion_coverage(sources, calls):
    coverage = [SourceCoverage(source) for source in sources]
    for call in calls:
        args, result = call.arguments, call.result or {}
        for item in coverage:
            meeting = item.source == "event"
            if call.tool_name == "get_message" and not meeting:
                chat = result.get("conversation") or {}
                if not call.success or not chat:
                    if args.get("message_id") in item.anchors:
                        item.interrupted = True
                    continue
                if item.source == "message" or chat.get("provider") == item.source:
                    rows = [row for row in chat.get("messages", []) if row.get("body") and not row.get("deleted")]
                    item.inspected |= bool(rows) and (not item.anchors or any(
                        str(row.get("message_id")) in item.anchors for row in rows
                    ))
                continue
            if call.tool_name == "get_events" and meeting:
                if call.success:
                    item.searched = True
                    item.inspected |= any(e.get("summary") or e.get("content") for e in result.get("events", []))
                    if not item.inspected and result.get("events"):
                        item.candidate_id = str(result["events"][0].get("id") or "")
                else:
                    item.interrupted = True
                continue
            if call.tool_name != "search_memories":
                continue
            kind = "event" if meeting else "message"
            if args.get("sources") and kind not in args["sources"]:
                continue
            if not meeting and args.get("provider") and item.source not in ("message", args["provider"]):
                continue
            if not call.success or result.get("error"):
                item.interrupted = True
                continue
            if "results" not in result:
                continue
            scoped_search = args.get("sources") == [kind] and not args.get("tags")
            item.searched |= scoped_search
            if scoped_search and not result["results"]:
                if args.get("query"):
                    item.keyword_missed = True
                elif args.get("contact_ids") or args.get("conversation_id"):
                    item.browsed_without_hits = True
            first_match = None
            for row in result["results"]:
                if (row.get("kind") == kind and row.get("id") and not row.get("deleted")
                        and (item.source in {"message", "event"} or row.get("provider") == item.source)):
                    item.anchors.add(str(row["id"]))
                    first_match = first_match or str(row["id"])
            if first_match:
                item.candidate_id = first_match
    return coverage
