import json
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
import skills
from skills.mobile_actions import ACTION_FIELDS, validate_mobile_actions


def envelope(action=None, answer=None):
    return {"version": 1, "summary": None, "answer": answer, "todos": [], "actions": [] if action is None else [action]}


class MobileActionsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.capabilities = {"skill": "mobile_actions_v1", "action_types": list(ACTION_FIELDS)}
        self.calendar = {"type": "CREATE_CALENDAR_EVENT", "title": "Coffee with Alex", "start_at": "2026-12-10T14:00:00-05:00", "end_at": "2026-12-10T14:30:00-05:00"}
        self.email = {"type": "COMPOSE_EMAIL", "to": "alex@example.com", "subject": "Coffee", "body": "See you\nat 2 PM."}

    def test_prompt_has_actual_capabilities_timezone_and_only_new_schema(self):
        messages = skills.get_skill("mobile_actions_v1").build_messages("Find a map", {"timezone": "Asia/Shanghai", "capabilities": {"skill": "mobile_actions_v1", "action_types": ["OPEN_MAP"]}})
        self.assertIn('"action_types": ["OPEN_MAP"]', messages[1]["content"])
        self.assertIn('"timezone": "Asia/Shanghai"', messages[1]["content"])
        self.assertIn('"enabled": "JSON boolean"', messages[1]["content"])
        self.assertNotIn("SEND_SMS", messages[1]["content"])
        self.assertIn("SEND_SMS", str(skills.get_skill("general_v1").schema_hint))

    def test_all_four_valid_action_shapes_and_exact_calendar_regression(self):
        for action in (self.calendar, self.email, {"type": "OPEN_MAP", "query": "北京天安门"}, {"type": "SET_TORCH", "enabled": False}):
            self.assertEqual(envelope(action), validate_mobile_actions(envelope(action), self.capabilities))
        import datetime as dt
        start = dt.datetime.fromisoformat(self.calendar["start_at"]).timestamp()
        self.assertEqual(1796929200, start)

    def test_empty_actions_need_nonempty_clarification(self):
        self.assertEqual("Which email address?", validate_mobile_actions(envelope(answer="Which email address?"), self.capabilities)["answer"])
        for answer in (None, "", "   ", 42):
            with self.assertRaises(ValueError): validate_mobile_actions(envelope(answer=answer), self.capabilities)

    def test_unsupported_capabilities_unknown_keys_and_multiple_actions_rejected(self):
        variants = [envelope({"type": "DIAL", "number": "123"}), envelope(dict(self.email, cc="other@example.com")), dict(envelope(self.calendar), extra=True), dict(envelope(self.calendar), actions=[self.calendar,self.calendar])]
        for payload in variants:
            with self.assertRaises(ValueError): validate_mobile_actions(payload, self.capabilities)
        with self.assertRaises(ValueError): validate_mobile_actions(envelope({"type":"SET_TORCH","enabled":True}), {"action_types":["OPEN_MAP"]})
        with self.assertRaises(ValueError): validate_mobile_actions(envelope(self.calendar), {})

    def test_email_header_injection_multiple_recipients_and_invalid_address_rejected(self):
        for field, values in {"to":["alex@example.com\r\nBcc:bad@example.com", "a@example.com,b@example.com", "Alex <alex@example.com>", ".a@example.com", "a..b@example.com", "a.@example.com", "a"*65+"@example.com", "a@"+"b"*64+".com"], "subject":["Hi\nBcc:bad@example.com","Hi\tthere","Hi\x00","Hi\x7f"], "body":["Hi\x00"]}.items():
            for value in values:
                with self.subTest(field=field,value=value), self.assertRaises(ValueError):
                    validate_mobile_actions(envelope(dict(self.email,**{field:value})),self.capabilities)

    def test_map_uri_controls_and_nonboolean_torch_rejected(self):
        for query in ("https://example.com", "geo:0,0", "javascript:alert(1)", "www.example.com", "Park\nextra", "Park\x7f"):
            with self.assertRaises(ValueError): validate_mobile_actions(envelope({"type":"OPEN_MAP","query":query}),self.capabilities)
        for enabled in ("true",1,0,None):
            with self.assertRaises(ValueError): validate_mobile_actions(envelope({"type":"SET_TORCH","enabled":enabled}),self.capabilities)

    def test_calendar_offset_and_order_validation(self):
        for end in ("2026-12-10T13:30:00-05:00","2026-12-10T14:30:00","2026-12-10T14:30:00+19:00"):
            with self.assertRaises(ValueError): validate_mobile_actions(envelope(dict(self.calendar,end_at=end)),self.capabilities)

    async def test_backend_rejects_invalid_new_skill_result_before_success(self):
        for provider in ("ollama", "vertex"):
            with patch.object(main,"_ollama_generate",AsyncMock(return_value=json.dumps(envelope({"type":"SET_TORCH","enabled":"true"})))) , patch.object(main,"_vertex_generate",AsyncMock(return_value=json.dumps(envelope({"type":"SET_TORCH","enabled":"true"})))):
                with self.assertRaises(ValueError):
                    await main._generate_structured(provider,"torch",{"capabilities":self.capabilities})

    async def test_backend_returns_am_pm_preview_from_local_calendar_fields(self):
        context = {"timezone": "America/Chicago", "capabilities": {
            **self.capabilities, "calendar_preview_v1": True,
        }}
        pending = dict(envelope(), pending_calendar_preview={
            "title": "Review", "local_date": "2027-05-10", "local_time": "02:00",
            "duration_minutes": 30, "ambiguity": "ampm",
        })
        with patch.object(main, "_vertex_generate", AsyncMock(return_value=json.dumps(pending))) as provider:
            result = await main._generate_structured("vertex", "Schedule Review at 2 for 30 minutes", context)
        self.assertIn("pending_calendar_preview", provider.await_args.args[0][0]["content"])
        self.assertEqual([], result["actions"])
        self.assertEqual({"title": "Review", "options": [
            {"start_at": "2027-05-10T02:00:00-05:00", "end_at": "2027-05-10T02:30:00-05:00"},
            {"start_at": "2027-05-10T14:00:00-05:00", "end_at": "2027-05-10T14:30:00-05:00"},
        ]}, result["pending_calendar_preview"])

    def test_dst_gap_uses_first_valid_time_and_fold_keeps_both_instants(self):
        capabilities = {**self.capabilities, "calendar_preview_v1": True}
        for ambiguity, day, clock, expected in (
            ("gap", "2027-03-14", "02:30", [
                ("2027-03-14T03:00:00-04:00", "2027-03-14T03:20:00-04:00"),
            ]),
            ("fold", "2027-11-07", "01:30", [
                ("2027-11-07T01:30:00-04:00", "2027-11-07T01:50:00-04:00"),
                ("2027-11-07T01:30:00-05:00", "2027-11-07T01:50:00-05:00"),
            ]),
        ):
            with self.subTest(ambiguity=ambiguity):
                pending = dict(envelope(), pending_calendar_preview={
                    "title": "Test event", "local_date": day, "local_time": clock,
                    "duration_minutes": 20, "ambiguity": "specified",
                })
                result = validate_mobile_actions(pending, capabilities, "America/New_York")
                self.assertEqual(expected, [
                    (option["start_at"], option["end_at"])
                    for option in result["pending_calendar_preview"]["options"]
                ])

    def test_pending_preview_requires_opt_in_and_excludes_native_action(self):
        preview = {
            "title": "Test event", "local_date": "2027-03-14", "local_time": "02:30",
            "duration_minutes": 20, "ambiguity": "specified",
        }
        enabled = {**self.capabilities, "calendar_preview_v1": True}
        for capabilities, action, zone in (
            (self.capabilities, None, "America/New_York"),
            (enabled, self.calendar, "America/New_York"),
            (enabled, None, "unknown-zone"),
            ({**enabled, "action_types": ["OPEN_MAP"]}, None, "America/New_York"),
        ):
            with self.subTest(capabilities=capabilities, action=action, zone=zone), self.assertRaises(ValueError):
                validate_mobile_actions(dict(envelope(action), pending_calendar_preview=preview), capabilities, zone)

    def test_unambiguous_local_time_uses_existing_calendar_action(self):
        capabilities = {**self.capabilities, "calendar_preview_v1": True}
        pending = dict(envelope(), pending_calendar_preview={
            "title": "Coffee with Alex", "local_date": "2026-12-10", "local_time": "14:00",
            "duration_minutes": 30, "ambiguity": "specified",
        })
        self.assertEqual(envelope(self.calendar), validate_mobile_actions(pending, capabilities, "America/New_York"))

    def test_bare_hour_is_not_committed_to_model_selected_meridiem(self):
        capabilities = {**self.capabilities, "calendar_preview_v1": True}
        action = dict(self.calendar, title="Review",
                      start_at="2027-05-10T02:00:00-05:00", end_at="2027-05-10T02:30:00-05:00")
        payload = envelope(action)
        result = validate_mobile_actions(
            payload, capabilities, "America/Chicago", "Schedule Review May 10, 2027 at 2 for 30 minutes.",
        )
        self.assertEqual([], result["actions"])
        self.assertEqual([
            "2027-05-10T02:00:00-05:00", "2027-05-10T14:00:00-05:00",
        ], [option["start_at"] for option in result["pending_calendar_preview"]["options"]])
        for instruction in (
            "Schedule Review May 10, 2027 at 2 AM for 30 minutes.",
            "Schedule Review May 10, 2027 at 2 for 30 minutes in the morning.",
        ):
            self.assertEqual(payload, validate_mobile_actions(payload, capabilities, "America/Chicago", instruction))

    async def test_general_v1_behavior_unchanged(self):
        with patch.object(main,"_ollama_generate",AsyncMock(return_value="legacy plain text")):
            payload=await main._generate_structured("ollama","hello",{"capabilities":{"skill":"general_v1"}})
            self.assertEqual("legacy plain text",payload["summary"])
