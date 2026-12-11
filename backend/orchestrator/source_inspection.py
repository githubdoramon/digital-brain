"""Inspection boundary for content originating outside Brain.

Inspection does not confer authority on source content. Consumers must always
present it as untrusted evidence, even when a future inspector returns findings.
The initial implementation deliberately does not inspect or persist content.
"""

from dataclasses import dataclass
from typing import Literal

MEDIA_LABELS = ("[Audio transcript]", "[Image description]")


@dataclass(frozen=True)
class SourceContext:
    owner: str
    provider: str
    source_id: str
    content_kind: str


@dataclass(frozen=True)
class InspectionResult:
    status: Literal["not_checked"] = "not_checked"


def inspect_source(context: SourceContext, text: str) -> InspectionResult:
    """Return internal inspection metadata; never rewrite or trust the text."""
    if not all((context.owner, context.provider, context.source_id, context.content_kind)):
        raise ValueError("invalid_source_context")
    if not isinstance(text, str):
        raise ValueError("invalid_source_text")
    return InspectionResult()


def contains_media_evidence(value) -> bool:
    """Detect labeled derived media in a tool payload or model message list."""
    if isinstance(value, str):
        return any(label in value for label in MEDIA_LABELS)
    if isinstance(value, dict):
        return any(contains_media_evidence(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_media_evidence(item) for item in value)
    return False
