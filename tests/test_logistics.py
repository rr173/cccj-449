import json
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from music_scheduler.errors import ApiError  # noqa: E402
from music_scheduler.http_server import make_handler  # noqa: E402
from music_scheduler.service import Service  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


class LogisticsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.service = Service(self.state_path)
        self.service.set_clock({"now": 990})

    def tearDown(self):
        self.tmp.cleanup()

    def make_site(self, routes=(("R-101", "R-102", 8), ("R-102", "R-101", 8),
                                ("R-102", "R-103", 6), ("R-103", "R-102", 6),
                                ("R-101", "R-103", 12), ("R-103", "R-101", 12))):
        for room_id in ("R-101", "R-102", "R-103"):
            self.service.create_room({"id": room_id, "name": room_id,
                                      "equipment_types": []})
        for a, b, minutes in routes:
            self.service.upsert_transport_route(
                {"from_room_id": a, "to_room_id": b, "minutes": minutes})

    def add_equipment(self, equipment_id="EP-1", room_id="R-101",
                      equipment_type="digital_piano"):
        return self.service.create_equipment({
            "id": equipment_id, "type": equipment_type,
            "initial_room_id": room_id})

    def add_mobile_course(self, course_id, room_id, window, duration=40,
                          auto_plan=False, equipment_type="digital_piano"):
        return self.service.create_course({
            "id": course_id, "window_start": window[0], "window_end": window[1],
            "reachable_room_ids": [room_id], "max_source_level": 50,
            "auto_plan": auto_plan,
            "phases": [{"duration_minutes": duration, "max_external_noise": 100,
                        "mobile_equipment_type": equipment_type}]})

    def assert_api(self, code, fn, *args, **kwargs):
        with self.assertRaises(ApiError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, json.dumps(ctx.exception.to_dict(),
                                                              ensure_ascii=False))
        return ctx.exception


class SolverLogisticsTests(LogisticsBase):
    def test_single_unit_chains_uses_with_delivery_and_adjusts_schedule(self):
        self.make_site()
        self.add_equipment()
        self.add_mobile_course("C-A", "R-101", (1000, 1040))
        self.add_mobile_course("C-B", "R-102", (1000, 1200))
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "executable",
                         json.dumps(plan.get("reasons"), ensure_ascii=False))
        by_course = {a["course_id"]: a for a in plan["assignments"]}
        # Acoustically both could start at 1000 in different rooms; the single
        # unit plus 8 transport minutes moves C-B to 1048.
        self.assertEqual(by_course["C-A"]["start"], 1000)
        self.assertEqual(by_course["C-B"]["start"], 1048)
        self.assertEqual(by_course["C-B"]["equipment_id"], "EP-1")
        self.assertGreater(plan["search_nodes"], 40)  # backtracking happened
        self.assertEqual(len(plan["deliveries"]), 1)
        delivery = plan["deliveries"][0]
        self.assertEqual((delivery["from_room_id"], delivery["to_room_id"],
                          delivery["planned_departure"],
                          delivery["planned_arrival"],
                          delivery["transport_minutes"]),
                         ("R-101", "R-102", 1040, 1048, 8))
        self.assertEqual(delivery["status"], "planned")
        self.assertEqual(delivery["serve_course_id"], "C-B")
        planned = [e for e in plan["equipment_assignments"] if e["state"] == "planned"]
        self.assertEqual({(e["course_id"], e["equipment_id"]) for e in planned},
                         {("C-A", "EP-1"), ("C-B", "EP-1")})

    def test_equipment_waits_in_room_without_delivery(self):
        self.make_site()
        self.add_equipment()
        self.add_mobile_course("C-A", "R-101", (1000, 1040))
        self.add_mobile_course("C-B", "R-101", (1000, 1200), duration=30)
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "executable")
        self.assertEqual(plan["deliveries"], [])
        by_course = {a["course_id"]: a for a in plan["assignments"]}
        self.assertEqual(by_course["C-B"]["start"], 1040)  # waits in place

    def test_fixed_room_equipment_cannot_substitute_mobile_unit(self):
        self.make_site()
        # Room lists the type as fixed equipment; no physical unit exists.
        self.service.update_room("R-101", {"equipment_types": ["digital_piano"]})
        self.add_mobile_course("C-A", "R-101", (1000, 1040))
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "infeasible")
        codes = {r["code"] for r in plan["reasons"]}
        self.assertIn("NO_USABLE_MOBILE_EQUIPMENT", codes)
        blocked = {(r.get("course_id"), r.get("phase_index")) for r in plan["reasons"]}
        self.assertIn(("C-A", 0), blocked)
        self.assertTrue(plan["search_exhausted"])

    def test_unregistered_cross_room_route_is_unavailable(self):
        # Only R-101 -> R-102 registered; unit is in R-103 and cannot reach R-102.
        self.make_site(routes=(("R-101", "R-102", 8),))
        self.add_equipment(room_id="R-103")
        self.add_mobile_course("C-A", "R-102", (1000, 1100))
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "infeasible")
        codes = {r["code"] for r in plan["reasons"]}
        self.assertIn("EQUIPMENT_ASSIGNMENT_FAILED", codes)
        diagnostics = plan["equipment_diagnostics"]
        self.assertTrue(diagnostics)
        failure_codes = {f["code"] for d in diagnostics
                         for f in d.get("unit_failures", [])}
        self.assertIn("NO_TRANSPORT_ROUTE", failure_codes)

    def test_phase_without_mobile_need_follows_original_rules(self):
        self.make_site()
        self.service.create_course({
            "id": "C-PLAIN", "window_start": 1000, "window_end": 1040,
            "reachable_room_ids": ["R-101"], "max_source_level": 50,
            "phases": [{"duration_minutes": 40, "max_external_noise": 100}]})
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "executable")
        self.assertEqual(plan["deliveries"], [])
        self.assertEqual(plan["equipment_assignments"], [])
        assignment = plan["assignments"][0]
        self.assertIsNone(assignment["equipment_id"])
        self.assertIsNone(assignment["mobile_equipment_type"])


class DeliveryExecutionTests(LogisticsBase):
    def setUp(self):
        super().setUp()
        self.make_site()
        self.add_equipment()
        self.add_mobile_course("C-A", "R-101", (1000, 1040))
        self.add_mobile_course("C-B", "R-102", (1000, 1200))
        self.plan = self.service.generate_plan({"now": 990})
        self.delivery = self.plan["deliveries"][0]

    def start_and_end_a(self):
        self.service.confirm_start("C-A", {"room_id": "R-101", "at_minute": 1000,
                                           "equipment_id": "EP-1"})
        self.service.confirm_end("C-A", {"phase_index": 0, "ended_at": 1040})

    def test_depart_requires_idle_equipment_at_origin(self):
        # Equipment is idle in R-101 but has not been used yet: depart works
        # only from the instruction origin.
        self.service.confirm_start("C-A", {"room_id": "R-101", "at_minute": 1000,
                                           "equipment_id": "EP-1"})
        self.assert_api("EQUIPMENT_NOT_IDLE", self.service.depart_delivery,
                        self.delivery["id"], {"at_minute": 1010})

    def test_depart_sign_flow_and_same_minute_chaining(self):
        self.start_and_end_a()
        departed = self.service.depart_delivery(self.delivery["id"],
                                                {"at_minute": 1040})
        self.assertEqual(departed["delivery"]["status"], "dispatched")
        self.assertEqual(departed["equipment"]["status"], "in_transit")
        self.assertIsNone(departed["equipment"]["location_room_id"])
        self.assert_api("DELIVERY_ALREADY_DISPATCHED", self.service.depart_delivery,
                        self.delivery["id"], {"at_minute": 1041})
        self.assert_api("DELIVERY_SIGN_TOO_EARLY", self.service.sign_delivery,
                        self.delivery["id"], {"at_minute": 1047})
        signed = self.service.sign_delivery(self.delivery["id"], {"at_minute": 1048})
        self.assertEqual(signed["delivery"]["status"], "signed")
        self.assertEqual(signed["equipment"]["status"], "idle")
        self.assertEqual(signed["equipment"]["location_room_id"], "R-102")
        self.assert_api("DELIVERY_ALREADY_SIGNED", self.service.sign_delivery,
                        self.delivery["id"], {"at_minute": 1049})

    def test_actions_registered_forward_per_equipment(self):
        self.start_and_end_a()
        self.service.depart_delivery(self.delivery["id"], {"at_minute": 1040})
        self.service.sign_delivery(self.delivery["id"], {"at_minute": 1048})
        # A new plan creates a follow-up instruction; departing it in the
        # "past" relative to the unit's last action is rejected.
        self.add_mobile_course("C-C", "R-101", (1048, 1200), duration=30)
        plan2 = self.service.generate_plan({"now": 1048})
        follow_up = plan2["deliveries"][0]
        self.assert_api("EQUIPMENT_ACTION_REGRESSES", self.service.depart_delivery,
                        follow_up["id"], {"at_minute": 1047})
        # Same minute as the last action is fine.
        resumed = self.service.depart_delivery(follow_up["id"], {"at_minute": 1048})
        self.assertEqual(resumed["delivery"]["status"], "dispatched")

    def test_replan_replaces_undispatched_keeps_dispatched(self):
        self.start_and_end_a()
        self.service.depart_delivery(self.delivery["id"], {"at_minute": 1040})
        self.service.set_clock({"now": 1042})
        self.add_mobile_course("C-C", "R-103", (1042, 1200), duration=30)
        plan2 = self.service.generate_plan({"now": 1042})
        self.assertEqual(plan2["status"], "executable")
        # The in-flight delivery keeps its id and destination and stays
        # signable; the new plan chains from its planned arrival.
        old = self.service.get_delivery(self.delivery["id"])["delivery"]
        self.assertEqual(old["status"], "dispatched")
        self.assertEqual(old["to_room_id"], "R-102")
        by_course = {a["course_id"]: a for a in plan2["assignments"]}
        self.assertEqual(by_course["C-B"]["start"], 1048)
        self.assertEqual(len(plan2["deliveries"]), 1)
        new_leg = plan2["deliveries"][0]
        self.assertEqual((new_leg["from_room_id"], new_leg["to_room_id"],
                          new_leg["planned_departure"]), ("R-102", "R-103", 1088))
        # Sign the original delivery after the replan and start C-B with it.
        self.service.sign_delivery(self.delivery["id"], {"at_minute": 1048})
        started = self.service.confirm_start(
            "C-B", {"room_id": "R-102", "at_minute": 1048, "equipment_id": "EP-1"})
        self.assertEqual(started["actual"]["equipment_id"], "EP-1")

    def test_undispatched_instruction_goes_stale_after_replan(self):
        self.start_and_end_a()
        self.service.depart_delivery(self.delivery["id"], {"at_minute": 1040})
        self.service.set_clock({"now": 1042})
        self.add_mobile_course("C-C", "R-103", (1042, 1200), duration=30)
        plan2 = self.service.generate_plan({"now": 1042})
        stale_id = plan2["deliveries"][0]["id"]
        # A third plan replaces plan2's un-dispatched instruction.
        self.service.sign_delivery(self.delivery["id"], {"at_minute": 1048})
        self.service.generate_plan({"now": 1048})
        self.assert_api("DELIVERY_INSTRUCTION_STALE", self.service.depart_delivery,
                        stale_id, {"at_minute": 1049})

    def test_overdue_delivery_excluded_until_signed(self):
        self.start_and_end_a()
        self.service.depart_delivery(self.delivery["id"], {"at_minute": 1040})
        # Planned arrival 1048 passes without sign-off: the unit is overdue.
        self.service.set_clock({"now": 1049})
        view = self.service.get_equipment("EP-1")
        self.assertTrue(view["overdue"])
        self.assertEqual(view["overdue_reason"], "DELIVERY_SIGN_OVERDUE")
        plan = self.service.generate_plan({"now": 1049})
        self.assertEqual(plan["status"], "infeasible")
        self.assertIn("NO_USABLE_MOBILE_EQUIPMENT",
                      {r["code"] for r in plan["reasons"]})
        # Late sign-off is still accepted and makes the unit plannable again.
        self.service.sign_delivery(self.delivery["id"], {"at_minute": 1050})
        plan_after = self.service.generate_plan({"now": 1050})
        self.assertEqual(plan_after["status"], "executable")

    def test_overdue_use_excluded_until_end_confirmed(self):
        self.start_and_end_a()
        self.service.depart_delivery(self.delivery["id"], {"at_minute": 1040})
        self.service.sign_delivery(self.delivery["id"], {"at_minute": 1048})
        self.service.confirm_start("C-B", {"room_id": "R-102", "at_minute": 1048,
                                           "equipment_id": "EP-1"})
        # A pending demand exists for the same single unit.
        self.add_mobile_course("C-C", "R-103", (1048, 1200), duration=30)
        self.service.set_clock({"now": 1089})  # expected end 1088 passed
        view = self.service.get_equipment("EP-1")
        self.assertTrue(view["overdue"])
        self.assertEqual(view["overdue_reason"], "USE_END_OVERDUE")
        plan = self.service.generate_plan({"now": 1089})
        self.assertEqual(plan["status"], "infeasible")
        blocked = {(r.get("course_id"), r.get("phase_index"))
                   for r in plan["reasons"]
                   if r["code"] == "NO_USABLE_MOBILE_EQUIPMENT"}
        self.assertIn(("C-C", 0), blocked)
        self.service.confirm_end("C-B", {"phase_index": 0, "ended_at": 1089})
        view = self.service.get_equipment("EP-1")
        self.assertFalse(view["overdue"])
        self.assertEqual(view["status"], "idle")
        plan_after = self.service.generate_plan({"now": 1089})
        self.assertEqual(plan_after["status"], "executable")


class EquipmentAcquireTests(LogisticsBase):
    def setUp(self):
        super().setUp()
        self.make_site()
        self.add_equipment()
        self.add_mobile_course("C-A", "R-101", (1000, 1040))
        self.add_mobile_course("C-B", "R-102", (1000, 1200))
        self.plan = self.service.generate_plan({"now": 990})

    def test_confirm_start_requires_plan_assigned_idle_unit_in_room(self):
        self.assert_api("EQUIPMENT_PLAN_MISMATCH", self.service.confirm_start,
                        "C-A", {"room_id": "R-101", "at_minute": 1000,
                                "equipment_id": "EP-OTHER"})
        started = self.service.confirm_start(
            "C-A", {"room_id": "R-101", "at_minute": 1000})
        self.assertEqual(started["actual"]["equipment_id"], "EP-1")
        self.assertEqual(started["equipment"]["status"], "in_use")
        # C-B's assigned unit is the same physical piano, now busy.
        self.assert_api("EQUIPMENT_NOT_IDLE", self.service.confirm_start,
                        "C-B", {"room_id": "R-102", "at_minute": 1000})

    def test_confirm_start_without_current_plan_assignment_rejected(self):
        # Invalidate the plan family: cancel both courses, admit a fresh one.
        self.service.cancel_course("C-A")
        self.service.cancel_course("C-B")
        self.add_mobile_course("C-Z", "R-101", (1000, 1040))
        # No plan generated yet for C-Z: no current assignment.
        self.assert_api("NO_CURRENT_EQUIPMENT_ASSIGNMENT", self.service.confirm_start,
                        "C-Z", {"room_id": "R-101", "at_minute": 1000})

    def test_release_only_at_stage_end_and_reuse_after(self):
        self.service.confirm_start("C-A", {"room_id": "R-101", "at_minute": 1000,
                                           "equipment_id": "EP-1"})
        self.service.confirm_end("C-A", {"phase_index": 0, "ended_at": 1040})
        view = self.service.get_equipment("EP-1")
        self.assertEqual(view["status"], "idle")
        self.assertEqual(view["location_room_id"], "R-101")
        delivery = self.plan["deliveries"][0]
        self.service.depart_delivery(delivery["id"], {"at_minute": 1040})
        self.service.sign_delivery(delivery["id"], {"at_minute": 1048})
        started = self.service.confirm_start(
            "C-B", {"room_id": "R-102", "at_minute": 1048, "equipment_id": "EP-1"})
        self.assertEqual(started["actual"]["equipment_id"], "EP-1")
        # Confirmed facts are never overwritten by later plans.
        self.service.generate_plan({"now": 1050})
        view = self.service.get_equipment("EP-1")
        self.assertEqual(view["status"], "in_use")
        self.assertEqual(view["use"]["course_id"], "C-B")

    def test_phase_only_end_then_delivery_in_transition_gap(self):
        # Two-phase course: end phase 0 only, run the delivery in the gap,
        # then confirm the next stage's arrival.
        self.service.cancel_course("C-A")
        self.service.cancel_course("C-B")
        self.service.create_course({
            "id": "C-E", "window_start": 1000, "window_end": 1200,
            "reachable_room_ids": ["R-101", "R-102"], "max_source_level": 50,
            "transition_minutes": 5, "auto_plan": False,
            "phases": [
                {"duration_minutes": 40, "max_external_noise": 100,
                 "transition_allowed": True,
                 "mobile_equipment_type": "digital_piano"},
                {"duration_minutes": 30, "max_external_noise": 100,
                 "mobile_equipment_type": "digital_piano"},
            ]})
        # Force the second phase into R-102 with a room-blocking course.
        self.service.create_course({
            "id": "C-BLOCK", "window_start": 1040, "window_end": 1080,
            "reachable_room_ids": ["R-101"], "max_source_level": 40,
            "auto_plan": False,
            "phases": [{"duration_minutes": 40, "max_external_noise": 100}]})
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "executable",
                         json.dumps(plan.get("reasons"), ensure_ascii=False))
        by_phase = {(a["course_id"], a["phase_index"]): a
                    for a in plan["assignments"]}
        self.assertEqual(by_phase[("C-E", 0)]["room_id"], "R-101")
        self.assertEqual(by_phase[("C-E", 1)]["room_id"], "R-102")
        self.assertEqual(len(plan["deliveries"]), 1)
        delivery = plan["deliveries"][0]
        self.assertEqual((delivery["planned_departure"], delivery["planned_arrival"]),
                         (1040, 1048))

        self.service.confirm_start("C-E", {"room_id": "R-101", "at_minute": 1000,
                                           "equipment_id": "EP-1"})
        ended = self.service.confirm_end(
            "C-E", {"phase_index": 0, "ended_at": 1040, "end_phase_only": True})
        self.assertTrue(ended["phase_only"])
        self.assertEqual(ended["course"]["runtime_state"], "active")
        self.assertEqual(ended["equipment"]["status"], "idle")
        self.service.depart_delivery(delivery["id"], {"at_minute": 1040})
        self.service.sign_delivery(delivery["id"], {"at_minute": 1048})
        moved = self.service.confirm_transition(
            "C-E", {"from_phase_index": 0, "to_phase_index": 1,
                    "to_room_id": "R-102", "arrived_at": 1048,
                    "equipment_id": "EP-1"})
        self.assertEqual(moved["actual"]["equipment_id"], "EP-1")
        self.assertEqual(moved["previous_actual"]["ended_at"], 1040)
        self.service.confirm_end("C-E", {"phase_index": 1, "ended_at": 1078})
        self.assertEqual(self.service.get_equipment("EP-1")["status"], "idle")


class RegistrationTests(LogisticsBase):
    def test_equipment_registration_validation(self):
        self.make_site()
        self.add_equipment()
        self.assert_api("EQUIPMENT_EXISTS", self.add_equipment)
        self.assert_api("NOT_FOUND", self.service.create_equipment,
                        {"id": "EP-2", "type": "digital_piano",
                         "initial_room_id": "R-NOPE"})
        view = self.service.get_equipment("EP-1")
        self.assertEqual(view["status"], "idle")
        self.assertEqual(view["location_room_id"], "R-101")
        self.assertEqual(view["home_room_id"], "R-101")

    def test_transport_route_upsert(self):
        self.make_site()
        route = self.service.upsert_transport_route(
            {"from_room_id": "R-101", "to_room_id": "R-102", "minutes": 9})
        self.assertFalse(route["created"])
        self.assertEqual(route["route"]["minutes"], 9)
        self.assertEqual(len(self.service.list_transport_routes()), 6)
        self.assert_api("NOT_FOUND", self.service.upsert_transport_route,
                        {"from_room_id": "R-101", "to_room_id": "R-X", "minutes": 1})

    def test_plan_invalidation_supersedes_planned_deliveries(self):
        # Acoustic link lets the first plan overlap a loud and a quiet class;
        # a new measured report invalidates the plan and its delivery orders.
        self.make_site()
        self.service.create_room_pair({
            "room_a_id": "R-101", "room_b_id": "R-102", "door_id": "D-12",
            "travel_minutes": 2,
            "directed": [
                {"source_room_id": "R-101", "target_room_id": "R-102",
                 "closed_transfer": "1/1000", "open_transfer": "1/10"},
                {"source_room_id": "R-102", "target_room_id": "R-101",
                 "closed_transfer": "1/1000", "open_transfer": "1/10"},
            ]})
        self.add_equipment()
        self.service.create_course({
            "id": "C-LOUD", "window_start": 1000, "window_end": 1040,
            "reachable_room_ids": ["R-101"], "max_source_level": 100,
            "auto_plan": False,
            "phases": [{"duration_minutes": 40, "max_external_noise": 1000}]})
        self.service.create_course({
            "id": "C-QUIET", "window_start": 1000, "window_end": 1200,
            "reachable_room_ids": ["R-102"], "max_source_level": 10,
            "auto_plan": False,
            "phases": [{"duration_minutes": 40, "max_external_noise": 5,
                        "mobile_equipment_type": "digital_piano"}]})
        plan = self.service.generate_plan({"now": 990})
        self.assertEqual(plan["status"], "executable")
        self.assertEqual(len(plan["deliveries"]), 1)
        delivery_id = plan["deliveries"][0]["id"]

        report = self.service.create_compliance_report({
            "id": "RPT-1", "effective_at": 1000, "station_id": "admin",
            "entries": [{"source_room_id": "R-101", "target_room_id": "R-102",
                         "door_state": "closed", "transfer": "1/1"}],
        })
        self.assertTrue(any(p["plan_id"] == plan["plan_id"]
                            for p in report["invalidated_plans"]))
        old_delivery = self.service.get_delivery(delivery_id)["delivery"]
        self.assertEqual(old_delivery["status"], "superseded")
        self.assert_api("DELIVERY_INSTRUCTION_STALE", self.service.depart_delivery,
                        delivery_id, {"at_minute": 992})
        # The report's follow-up solve reschedules the quiet class with a new
        # delivery instruction.
        self.assertEqual(report["plan"]["status"], "executable")
        quiet = next(a for a in report["plan"]["assignments"]
                     if a["course_id"] == "C-QUIET")
        self.assertGreaterEqual(quiet["start"], 1040)
        self.assertEqual(len(report["plan"]["deliveries"]), 1)
        self.assertNotEqual(report["plan"]["deliveries"][0]["id"], delivery_id)


class HttpLogisticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.service = Service(self.state_path)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.service))
        self.server.RequestHandlerClass.log_message = lambda *a, **k: None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw.decode("utf-8") or "{}")

    def build_site(self):
        self.call("POST", "/api/clock", {"now": 990})
        for room_id in ("R-101", "R-102"):
            self.call("POST", "/api/rooms", {"id": room_id, "equipment_types": []})
        self.call("POST", "/api/transport-routes",
                  {"from_room_id": "R-101", "to_room_id": "R-102", "minutes": 8})
        self.call("POST", "/api/transport-routes",
                  {"from_room_id": "R-102", "to_room_id": "R-101", "minutes": 8})
        self.call("POST", "/api/equipment",
                  {"id": "EP-1", "type": "digital_piano", "initial_room_id": "R-101"})
        for course_id, room, w_end in (("C-A", "R-101", 1040), ("C-B", "R-102", 1200)):
            self.call("POST", "/api/courses", {
                "id": course_id, "window_start": 1000, "window_end": w_end,
                "reachable_room_ids": [room], "max_source_level": 50,
                "auto_plan": False,
                "phases": [{"duration_minutes": 40, "max_external_noise": 100,
                            "mobile_equipment_type": "digital_piano"}]})
        status, plan = self.call("POST", "/api/plans/generate", {"now": 990})
        self.assertEqual(status, 200)
        self.assertEqual(plan["status"], "executable")
        return plan["deliveries"][0]

    def test_http_queries_and_idempotent_sign(self):
        delivery = self.build_site()
        status, catalog = self.call("GET", "/api")
        self.assertTrue(any("deliveries" in e for e in catalog["endpoints"]))
        status, eq_list = self.call("GET", "/api/equipment")
        self.assertEqual(eq_list["equipment"][0]["status"], "idle")
        status, current = self.call("GET", "/api/deliveries/current")
        self.assertEqual(len(current["planned_instructions"]), 1)
        self.assertEqual(current["planned_instructions"][0]["id"], delivery["id"])

        self.call("POST", "/api/courses/C-A/confirm-start",
                  {"room_id": "R-101", "at_minute": 1000, "equipment_id": "EP-1"})
        self.call("POST", "/api/courses/C-A/confirm-end",
                  {"phase_index": 0, "ended_at": 1040})
        status, dep = self.call("POST", f"/api/deliveries/{delivery['id']}/depart",
                                {"at_minute": 1040, "request_id": "dep-1"})
        self.assertEqual(status, 200)
        # Replay with the same request id returns the first result.
        status, dep_replay = self.call("POST", f"/api/deliveries/{delivery['id']}/depart",
                                       {"at_minute": 1040, "request_id": "dep-1"})
        self.assertEqual(status, 200)
        self.assertEqual(dep_replay["delivery"]["departed_at"], 1040)
        # Same id with a different body is rejected.
        status, conflict = self.call("POST", f"/api/deliveries/{delivery['id']}/depart",
                                     {"at_minute": 1041, "request_id": "dep-1"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_REUSED")
        status, signed = self.call("POST", f"/api/deliveries/{delivery['id']}/sign",
                                   {"at_minute": 1048, "request_id": "sign-1"})
        self.assertEqual(signed["delivery"]["status"], "signed")
        status, ledger = self.call("GET", "/api/deliveries?equipment_id=EP-1")
        self.assertEqual(len(ledger["deliveries"]), 1)
        status, one = self.call("GET", f"/api/deliveries/{delivery['id']}")
        self.assertEqual(one["delivery"]["status"], "signed")
        status, missing = self.call("GET", "/api/deliveries/DLV-NOPE")
        self.assertEqual(status, 404)

    def test_http_idempotency_survives_restart(self):
        delivery = self.build_site()
        self.call("POST", "/api/courses/C-A/confirm-start",
                  {"room_id": "R-101", "at_minute": 1000, "equipment_id": "EP-1"})
        self.call("POST", "/api/courses/C-A/confirm-end",
                  {"phase_index": 0, "ended_at": 1040})
        self.call("POST", f"/api/deliveries/{delivery['id']}/depart",
                  {"at_minute": 1040, "request_id": "dep-restart"})
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        # Reopen against the same state file.
        self.service = Service(self.state_path)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.service))
        self.server.RequestHandlerClass.log_message = lambda *a, **k: None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        status, replay = self.call("POST", f"/api/deliveries/{delivery['id']}/depart",
                                   {"at_minute": 1040, "request_id": "dep-restart"})
        self.assertEqual(status, 200)
        self.assertEqual(replay["delivery"]["status"], "dispatched")
        status, eq = self.call("GET", "/api/equipment/EP-1")
        self.assertEqual(eq["equipment"]["status"], "in_transit")

    def test_concurrent_depart_and_acquire_single_winner(self):
        delivery = self.build_site()
        results = []
        barrier = threading.Barrier(2)

        def depart(tag):
            barrier.wait()
            results.append((tag, self.call(
                "POST", f"/api/deliveries/{delivery['id']}/depart",
                {"at_minute": 1000, "request_id": f"dep-{tag}"})))

        threads = [threading.Thread(target=depart, args=(i,)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        statuses = sorted(payload["delivery"]["status"] if status == 200
                          else payload["error"]["code"]
                          for _, (status, payload) in results)
        self.assertEqual(statuses, ["DELIVERY_ALREADY_DISPATCHED", "dispatched"])
        status, eq = self.call("GET", "/api/equipment/EP-1")
        self.assertEqual(eq["equipment"]["status"], "in_transit")

    def test_concurrent_confirm_start_single_equipment_winner(self):
        self.build_site()
        # Both courses have plan assignments for EP-1 (sequenced); confirming
        # both at minute 1000 races for the same idle unit.
        outcomes = []
        barrier = threading.Barrier(2)

        def start(course, tag):
            barrier.wait()
            outcomes.append((course, self.call(
                "POST", f"/api/courses/{course}/confirm-start",
                {"room_id": "R-101" if course == "C-A" else "R-102",
                 "at_minute": 1000, "equipment_id": "EP-1",
                 "request_id": f"start-{tag}"})))

        threads = [threading.Thread(target=start, args=("C-A", "a")),
                   threading.Thread(target=start, args=("C-B", "b"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        codes = sorted(status for _, (status, _) in outcomes)
        self.assertEqual(codes, [200, 409])
        loser = next(payload for status, payload in
                     [(s, p) for _, (s, p) in outcomes] if status == 409)
        self.assertEqual(loser["error"]["code"], "EQUIPMENT_NOT_IDLE")
        status, eq = self.call("GET", "/api/equipment/EP-1")
        self.assertEqual(eq["equipment"]["status"], "in_use")


class ExampleScriptTests(unittest.TestCase):
    def test_rerunnable_logistics_demo_passes(self):
        import subprocess
        script = ROOT / "examples" / "logistics_demo.py"
        completed = subprocess.run(
            [sys.executable, str(script)],
            capture_output=True, text=True, timeout=300)
        self.assertEqual(completed.returncode, 0,
                         completed.stdout[-3000:] + completed.stderr[-3000:])
        self.assertIn("LOGISTICS DEMO OK", completed.stdout)


if __name__ == "__main__":
    unittest.main()
