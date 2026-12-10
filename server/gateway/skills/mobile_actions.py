"""Versioned, allowlisted mobile suggestions; native execution belongs to clients."""
import datetime as dt
import re

ACTION_FIELDS = {
    "CREATE_CALENDAR_EVENT": {"type", "title", "start_at", "end_at"},
    "OPEN_MAP": {"type", "query"},
    "COMPOSE_EMAIL": {"type", "to", "subject", "body"},
    "SET_TORCH": {"type", "enabled"},
}
SCHEMA = {
    "version": 1, "summary": "string|null", "answer": "string|null", "todos": [],
    "actions": [
        {"type": "CREATE_CALENDAR_EVENT", "title": "string", "start_at": "RFC3339 with UTC offset", "end_at": "RFC3339 with UTC offset"},
        {"type": "OPEN_MAP", "query": "plain location text, never URL"},
        {"type": "COMPOSE_EMAIL", "to": "one explicit email address", "subject": "string", "body": "string"},
        {"type": "SET_TORCH", "enabled": "JSON boolean"},
    ],
}


def _text(value, maximum=4096, nonempty=True, single_line=False):
    if not isinstance(value, str) or len(value) > maximum or (nonempty and not value.strip()):
        raise ValueError("Invalid action text")
    if any((ord(char) < 32 and char not in "\n\t") or ord(char) == 127 for char in value) or (single_line and any(ord(char) < 32 for char in value)):
        raise ValueError("Invalid action text")
    return value


def _instant(value):
    _text(value, 64, single_line=True)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})", value):
        raise ValueError("Calendar timestamps require explicit offsets")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if abs(parsed.utcoffset().total_seconds()) > 18 * 3600:
        raise ValueError("Invalid UTC offset")
    return parsed.astimezone(dt.timezone.utc)


def validate_mobile_actions(payload, capabilities):
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("Unsupported mobile action envelope")
    if set(payload) - {"version", "summary", "answer", "todos", "actions"}:
        raise ValueError("Unknown envelope fields")
    for field in ("summary", "answer"):
        if payload.get(field) is not None:
            _text(payload[field], 4096, nonempty=False)
    if payload.get("todos", []) != []:
        raise ValueError("Mobile actions do not include todos")
    actions = payload.get("actions")
    if not isinstance(actions, list) or len(actions) > 1:
        raise ValueError("Expected at most one action")
    allowed = capabilities.get("action_types") if isinstance(capabilities, dict) else None
    if not isinstance(allowed, list) or any(not isinstance(kind, str) or kind not in ACTION_FIELDS for kind in allowed):
        raise ValueError("Invalid runtime action capabilities")
    if not actions:
        _text(payload.get("answer"), 4096)
        return payload
    action = actions[0]
    if not isinstance(action, dict) or action.get("type") not in allowed:
        raise ValueError("Unsupported action for this device")
    kind = action["type"]
    if set(action) != ACTION_FIELDS[kind]:
        raise ValueError("Unexpected action fields")
    if kind == "CREATE_CALENDAR_EVENT":
        _text(action["title"], 256, single_line=True)
        if _instant(action["end_at"]) <= _instant(action["start_at"]):
            raise ValueError("Calendar end must follow start")
    elif kind == "OPEN_MAP":
        query = _text(action["query"], 512, single_line=True)
        if re.search(r"[a-zA-Z][a-zA-Z0-9+.-]*:|://|www\.", query, re.I):
            raise ValueError("Map query must be location text")
    elif kind == "COMPOSE_EMAIL":
        recipient = _text(action["to"], 254, single_line=True)
        if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+", recipient):
            raise ValueError("Expected exactly one email address")
        local, domain = recipient.rsplit("@", 1)
        if len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local or any(len(label) > 63 for label in domain.split(".")):
            raise ValueError("Invalid email address")
        _text(action["subject"], 256, nonempty=False, single_line=True)
        _text(action["body"], 8192, nonempty=False)
    elif type(action["enabled"]) is not bool:
        raise ValueError("Torch enabled must be a JSON boolean")
    return payload
