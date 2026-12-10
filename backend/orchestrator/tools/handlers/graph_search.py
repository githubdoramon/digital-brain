"""Tool entrypoint for exact relationships and hybrid record discovery."""

from pydantic import ValidationError

import graph_search


def handle_search_graph(args, state=None, *, user_email=None, **kwargs):
    if not user_email:
        return {"error": "An authenticated owner is required"}
    try:
        request = graph_search.RelationshipSearchRequest.model_validate(args)
        result = graph_search.search(user_email, request)
    except ValidationError as exc:
        return {"error": ". ".join(issue["msg"] for issue in exc.errors())}
    except (ValueError, graph_search.SearchUnavailable) as exc:
        return {"error": str(exc)}
    for row in result["results"]:
        row["kind"] = request.kind
        row["id"] = row["record_id"]
    return {**result, "count": len(result["results"])}
