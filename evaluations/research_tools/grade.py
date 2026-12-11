"""Grade a production assistant message with real function calls."""

import json


def grade(expected, message):
    if not isinstance(message, dict):
        return False
    actions = [
        c.get("function")
        for c in message.get("tool_calls") or []
        if isinstance(c, dict)
    ]
    actions = [
        a
        for a in actions
        if isinstance(a, dict) and a.get("name") != "record_workspace_passage"
    ]
    if len(actions) != 1 or actions[0].get("name") != expected["tool"]:
        return False
    args = actions[0].get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            return False
    if not isinstance(args, dict):
        return False
    defaults = {"view": "exchange", "query": ""}
    return all(
        args.get(k, defaults.get(k)) == v for k, v in expected["arguments"].items()
    )
