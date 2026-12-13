"""Bounded local rejection records, retained independently of rotating logs."""

import json

from observability.diagnostics import redacted_json


def subject_failure_reason(reason):
    # Only controller-defined categories may enter the progress report.
    if isinstance(reason, str) and reason in {
        "entity_binding_changed", "invalid_entity_definition", "entity_label_not_in_cited_evidence",
        "duplicate_entity_ref", "unknown_subject_ref",
    }:
        return reason
    return "unclassified"


def rejection_details(error, batch=()):
    original = error.__cause__ or error
    data = {
        "error_type": type(error).__name__,
        "details": getattr(original, "details", {}),
        "source_refs": [f"{row['source_id']}:{row['part']}" for row in batch],
    }
    status = getattr(getattr(original, "response", None), "status_code", None)
    if isinstance(status, int):
        data["http_status"] = status
        for key in ("limit", "input_limit", "context_limit"):
            value = getattr(original, key, None)
            if isinstance(value, int):
                data[key] = value
    encoded = redacted_json(data)
    if len(encoded) > 12000:
        result = {"truncated": True, "preview": encoded[:11000], "original_chars": len(encoded)}
        if getattr(original, "code", None) == "invalid_subject":
            result["details"] = {"reason": subject_failure_reason(data["details"].get("reason"))}
        return result
    return json.loads(encoded)
