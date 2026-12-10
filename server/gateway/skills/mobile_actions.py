"""Versioned, allowlisted mobile suggestions; native execution belongs to clients."""
import datetime as dt
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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

PENDING_CALENDAR_PROMPT = """
Calendar preview exception to the clarification rules above: if the user requests just
one calendar event and gives its title, date, local start time and duration (or an
end time from which duration is clear), return a JSON object like this, replacing the
example values with details from the request:
{"version":1,"summary":null,"answer":null,"todos":[],"actions":[],
 "pending_calendar_preview":{"title":"Practice","local_date":"2028-06-10",
 "local_time":"04:15","duration_minutes":45,"ambiguity":"ampm"}}
Use double-quoted JSON keys and strings. Do not wrap the object in Markdown.
Use YYYY-MM-DD, HH:MM and a positive integer duration in minutes. For an unspecified
AM/PM, use ambiguity="ampm" and preserve the given hour from 01 to 12. Otherwise use
ambiguity="specified" and a 24-hour clock. Do not adjust the user's wall time or infer
an offset. The server calculates the offsets and detects daylight-saving transitions.
Use this form only for wall times in context.timezone. Omit it when the request
specifies a different time zone, contains explicit UTC offsets, or leaves the
date, start time or duration unknown. Follow the regular action or clarification
rules in those cases.
"""


def supports_pending_calendar(capabilities):
    return (
        isinstance(capabilities, dict)
        and capabilities.get("calendar_preview_v1") is True
        and isinstance(capabilities.get("action_types"), list)
        and "CREATE_CALENDAR_EVENT" in capabilities["action_types"]
    )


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


def _local_instants(wall_time, zone):
    instants = set()
    for fold in (0, 1):
        utc_time = wall_time.replace(tzinfo=zone, fold=fold).astimezone(dt.timezone.utc)
        if utc_time.astimezone(zone).replace(tzinfo=None) == wall_time:
            instants.add(utc_time)
    return sorted(instants)


def _first_time_after_gap(wall_time, zone):
    suggestion = wall_time + dt.timedelta(minutes=1)
    while suggestion.date() == wall_time.date():
        instants = _local_instants(suggestion, zone)
        if instants:
            return instants[:1]
        suggestion += dt.timedelta(minutes=1)
    return []


def _calendar_preview_options(preview, timezone):
    expected = {"title", "local_date", "local_time", "duration_minutes", "ambiguity"}
    if not isinstance(preview, dict) or set(preview) != expected:
        raise ValueError("Invalid pending calendar fields")
    title = _text(preview["title"], 256, single_line=True)
    day = _text(preview["local_date"], 10, single_line=True)
    clock = _text(preview["local_time"], 5, single_line=True)
    minutes = preview["duration_minutes"]
    if type(minutes) is not int or minutes <= 0:
        raise ValueError("Invalid pending calendar duration")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", clock):
        raise ValueError("Expected local calendar date and time")
    wall_time = dt.datetime.fromisoformat(f"{day}T{clock}")
    try:
        zone = ZoneInfo(_text(timezone, 128, single_line=True))
        ambiguity = preview["ambiguity"]
        instants = _local_instants(wall_time, zone)
        if ambiguity == "ampm" and 1 <= wall_time.hour <= 12:
            morning = wall_time.replace(hour=wall_time.hour % 12)
            afternoon = morning.replace(hour=morning.hour + 12)
            morning_instants = _local_instants(morning, zone)
            afternoon_instants = _local_instants(afternoon, zone)
            if len(morning_instants) != 1 or len(afternoon_instants) != 1:
                raise ValueError("AM/PM options require unambiguous local times")
            instants = morning_instants + afternoon_instants
        elif ambiguity != "specified":
            raise ValueError("Invalid pending calendar ambiguity")
        needs_choice = ambiguity == "ampm" or len(instants) != 1
        if not instants:
            instants = _first_time_after_gap(wall_time, zone)
        duration = dt.timedelta(minutes=minutes)
        options = [
            {
                "start_at": start.astimezone(zone).isoformat(),
                "end_at": (start + duration).astimezone(zone).isoformat(),
            }
            for start in instants
        ]
    except (OverflowError, ZoneInfoNotFoundError):
        raise ValueError("Calendar preview time is out of range or unknown") from None
    if not options:
        raise ValueError("No valid preview time on the requested date")
    for option in options:
        _instant(option["start_at"])
        _instant(option["end_at"])
    return needs_choice, {"title": title, "options": options}


def _preview_unmarked_hour(action, instruction, timezone, start, end):
    # An absolute timestamp can conceal a model assumption about a bare wall-clock hour.
    hours = re.findall(r"\bat\s+(1[0-2]|[1-9])(?::([0-5][0-9]))?\s+for\b", instruction, re.I)
    if len(hours) != 1 or re.search(
        r"\b(?:[ap]\.?m\.?|morning|afternoon|evening|night|noon|midnight)\b", instruction, re.I,
    ):
        return None
    try:
        wall_time = start.astimezone(ZoneInfo(_text(timezone, 128, single_line=True)))
    except (OverflowError, ZoneInfoNotFoundError):
        return None
    hour, minute = hours[0]
    seconds = (end - start).total_seconds()
    if wall_time.hour % 12 != int(hour) % 12 or wall_time.minute != int(minute or 0) or seconds % 60:
        return None
    preview = {
        "title": action["title"],
        "local_date": wall_time.date().isoformat(),
        "local_time": f"{int(hour):02}:{int(minute or 0):02}",
        "duration_minutes": int(seconds // 60),
        "ambiguity": "ampm",
    }
    return _calendar_preview_options(preview, timezone)[1]


def validate_mobile_actions(payload, capabilities, timezone=None, instruction=""):
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError("Unsupported mobile action envelope")
    if set(payload) - {"version", "summary", "answer", "todos", "actions", "pending_calendar_preview"}:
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
    if "pending_calendar_preview" in payload:
        if actions or not supports_pending_calendar(capabilities):
            raise ValueError("Pending calendar preview is unavailable")
        needs_choice, preview = _calendar_preview_options(payload["pending_calendar_preview"], timezone)
        if needs_choice:
            return {**payload, "pending_calendar_preview": preview}
        resolved = {
            **{key: value for key, value in payload.items() if key != "pending_calendar_preview"},
            "actions": [{"type": "CREATE_CALENDAR_EVENT", "title": preview["title"], **preview["options"][0]}],
        }
        return validate_mobile_actions(resolved, capabilities, timezone, instruction)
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
        start = _instant(action["start_at"])
        end = _instant(action["end_at"])
        if end <= start:
            raise ValueError("Calendar end must follow start")
        if supports_pending_calendar(capabilities):
            preview = _preview_unmarked_hour(action, instruction, timezone, start, end)
            if preview is not None:
                return {**payload, "actions": [], "pending_calendar_preview": preview}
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
