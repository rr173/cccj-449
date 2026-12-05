import json
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from music_scheduler.http_server import make_handler  # noqa: E402
from music_scheduler.service import Service  # noqa: E402


class CoreScenarioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.service = Service(self.state_path)

    def tearDown(self):
        self.tmp.cleanup()

    def make_two_rooms(self):
        self.service.create_room({"id": "R1", "name": "钢琴房",
                                  "equipment_types": ["piano"]})
        self.service.create_room({"id": "R2", "name": "小提琴房",
                                  "equipment_types": ["violin"]})
        self.service.create_room_pair({
            "room_a_id": "R1",
            "room_b_id": "R2",
            "door_id": "D12",
            "travel_minutes": 2,
            "directed": [
                {"source_room_id": "R1", "target_room_id": "R2",
                 "closed_transfer": "1/10", "open_transfer": "1/2"},
                {"source_room_id": "R2", "target_room_id": "R1",
                 "closed_transfer": "1/100", "open_transfer": "1/20"},
            ],
        })
        self.service.set_clock({"now": 100})

    def test_exact_rational_noise_shifts_to_avoid_overlap(self):
        self.make_two_rooms()
        self.service.create_course({
            "id": "C-PIANO", "name": "钢琴",
            "window_start": 100, "window_end": 200,
            "duration_minutes": 60, "equipment_type": "piano",
            "reachable_room_ids": ["R1"], "max_source_level": 100,
            "phases": [{"duration_minutes": 60, "max_external_noise": 100}],
        })
        self.service.create_course({
            "id": "C-VIOLIN", "name": "小提琴",
            "window_start": 100, "window_end": 200,
            "duration_minutes": 30, "equipment_type": "violin",
            "reachable_room_ids": ["R2"], "max_source_level": 10,
            "phases": [{"duration_minutes": 30, "max_external_noise": 5}],
        })

        result = self.service.generate_plan({"now": 100})
        self.assertEqual(result["status"], "executable", json.dumps(result, ensure_ascii=False, indent=2))
        by_course = {(a["course_id"], a["phase_index"]): a for a in result["assignments"]}
        piano = by_course[("C-PIANO", 0)]
        violin = by_course[("C-VIOLIN", 0)]
        self.assertEqual((piano["start"], piano["end"]), (100, 160))
        # R1->R2 closed coefficient 1/10 gives 10 energy, over violin tolerance 5.
        # The exact solver moves the 30-minute violin block to the boundary.
        self.assertEqual((violin["start"], violin["end"]), (160, 190))
        self.assertEqual(result["noise_check"]["new_violations"], [])

    def test_report_violates_actual_fact_invalidates_old_plan_and_continues(self):
        demo = self.service.seed_demo({"base_minute": 1000, "reset": True})
        self.assertEqual(demo["initial_plan"]["status"], "executable")
        old_plan_id = demo["initial_plan"]["plan_id"]

        start_v = self.service.confirm_start("C-VIOLIN", {
            "room_id": "R-B", "at_minute": 1000, "station_id": "station-1",
            "request_id": "start-violin"})
        start_p = self.service.confirm_start("C-PERC", {
            "room_id": "R-C", "at_minute": 1000, "station_id": "station-2",
            "request_id": "start-perc"})
        self.assertEqual(start_v["actual"]["started_at"], 1000)
        self.assertEqual(start_p["actual"]["room_id"], "R-C")

        report = self.service.create_compliance_report({
            "id": "RPT-NEW-1",
            "effective_at": 1000,
            "station_id": "admin",
            "note": "C->B closed door measured worse",
            "entries": [{
                "source_room_id": "R-C", "target_room_id": "R-B",
                "door_state": "closed", "transfer": "1/2",
            }],
        })
        self.assertTrue(report["ok"])
        self.assertEqual(len(report["violations"]), 1)
        violation = report["violations"][0]
        self.assertEqual((violation["start"], violation["end"]), (1000, 1030))
        self.assertEqual(violation["course_id"], "C-VIOLIN")
        self.assertEqual(violation["load"], "60")
        self.assertEqual(violation["excess"], "55")
        self.assertTrue(any(p["plan_id"] == old_plan_id and p["violation_count"] >= 2
                           for p in report["invalidated_plans"]))

        old_plan = self.service.get_plan(old_plan_id)
        self.assertEqual(old_plan["status"], "invalidated")
        self.assertEqual(old_plan["invalidated_by_report_id"], "RPT-NEW-1")

        new_plan = report["plan"]
        self.assertEqual(new_plan["status"], "executable",
                         json.dumps(new_plan, ensure_ascii=False, indent=2)[:4000])
        self.assertEqual(new_plan["noise_check"]["new_violations"], [])
        actual_keys = {(a["course_id"], a["phase_index"]): a for a in new_plan["assignments"]
                        if a["state"] == "actual"}
        self.assertEqual(actual_keys[("C-VIOLIN", 0)]["room_id"], "R-B")
        self.assertEqual(actual_keys[("C-PERC", 0)]["room_id"], "R-C")
        # The new planned violin stage starts after the loud percussion block.
        violin_next = next(a for a in new_plan["assignments"]
                           if a["course_id"] == "C-VIOLIN" and a["phase_index"] == 1)
        self.assertGreaterEqual(violin_next["start"], 1045)

        # Old report remains reviewable after restart.
        reopened = Service(self.state_path)
        reports = reopened.list_reports()
        self.assertEqual([r["id"] for r in reports], ["RPT-NEW-1"])
        fetched = reopened.get_report("RPT-NEW-1")
        self.assertEqual(fetched["entries"][0]["transfer"], "1/2")
        self.assertEqual(len(reopened.list_violations()["records"]), 3)

    def test_static_domain_failures_return_joint_infeasible(self):
        self.service.create_room({"id": "R-VIOLIN", "equipment_types": ["violin"]})
        self.service.create_room({"id": "R-PIANO", "equipment_types": ["piano"]})
        self.service.set_clock({"now": 0})
        self.service.create_course({
            "id": "C-NO-ROOM", "window_start": 0, "window_end": 100,
            "duration_minutes": 30, "equipment_type": "piano",
            "reachable_room_ids": ["R-VIOLIN"], "max_source_level": 10,
            "phases": [{"duration_minutes": 30, "max_external_noise": 100}],
        })
        self.service.create_course({
            "id": "C-LATE", "window_start": 0, "window_end": 100,
            "duration_minutes": 30, "equipment_type": "piano",
            "reachable_room_ids": ["R-PIANO"], "max_source_level": 10,
            "phases": [{"duration_minutes": 30, "max_external_noise": 100}],
        })
        self.service.set_clock({"now": 90})
        result = self.service.generate_plan({"now": 90})
        self.assertEqual(result["status"], "infeasible")
        codes = {reason["code"] for reason in result["reasons"]}
        self.assertIn("NO_ALLOWED_EQUIPMENT_ROOM", codes)
        self.assertIn("WINDOW_TOO_SHORT", codes)

    def test_transition_confirmation_enforces_boundary_and_gap(self):
        demo = self.service.seed_demo({"base_minute": 2000, "reset": True})
        self.service.generate_plan({"now": 2000})
        self.service.confirm_start("C-VIOLIN", {
            "room_id": "R-B", "at_minute": 2000, "station_id": "s1"})
        # Phase 0 ends at 2030.  Moving to R-A needs five transition minutes
        # and R-A is equipment-compatible with violin.
        with self.assertRaises(Exception) as ctx:
            self.service.confirm_transition("C-VIOLIN", {
                "from_phase_index": 0, "to_phase_index": 1,
                "to_room_id": "R-A", "arrived_at": 2032, "station_id": "s1"})
        self.assertEqual(ctx.exception.code, "TRANSITION_TOO_SHORT")

        moved = self.service.confirm_transition("C-VIOLIN", {
            "from_phase_index": 0, "to_phase_index": 1,
            "to_room_id": "R-A", "arrived_at": 2035, "station_id": "s2",
            "request_id": "move-violin"})
        self.assertEqual(moved["actual"]["room_id"], "R-A")
        self.assertEqual(moved["actual"]["started_at"], 2035)
        actuals = self.service.get_course("C-VIOLIN")["actuals"]
        self.assertEqual(actuals["0"]["status"], "completed")
        self.assertEqual(actuals["1"]["status"], "active")

        ended = self.service.confirm_end("C-VIOLIN", {
            "phase_index": 1, "ended_at": 2070, "station_id": "s2"})
        self.assertEqual(ended["course"]["runtime_state"], "ended")
        self.assertEqual(self.service.get_course("C-VIOLIN")["runtime_state"], "ended")


class HttpConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.service = Service(Path(self.tmp.name) / "http-state.json")
        self.service.create_room({"id": "R1", "equipment_types": ["piano"]})
        self.service.create_room({"id": "R2", "equipment_types": ["violin"]})
        self.service.create_room_pair({
            "room_a_id": "R1", "room_b_id": "R2", "door_id": "D12",
            "directed": [
                {"source_room_id": "R1", "target_room_id": "R2",
                 "closed_transfer": "1/100", "open_transfer": "1/2"},
                {"source_room_id": "R2", "target_room_id": "R1",
                 "closed_transfer": "1/100", "open_transfer": "1/2"},
            ]})
        self.service.set_clock({"now": 3000})
        self.service.create_course({
            "id": "C1", "window_start": 3000, "window_end": 3200,
            "duration_minutes": 40, "equipment_type": "piano",
            "reachable_room_ids": ["R1"], "max_source_level": 10,
            "phases": [{"duration_minutes": 40, "max_external_noise": 100}],
        })
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.service))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        data = json.dumps(body or {}).encode() if body is not None else None
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        return response.status, json.loads(raw.decode() or "{}")

    def test_concurrent_door_and_start_records_are_consistent(self):
        barrier = threading.Barrier(2)
        outcomes = []

        def door_station():
            barrier.wait()
            outcomes.append(("door",) + self.request("POST", "/api/doors/D12/confirm", {
                "state": "open", "at_minute": 3000, "station_id": "station-door",
                "request_id": "door-open-once",
            }))

        def start_station():
            barrier.wait()
            outcomes.append(("start",) + self.request(
                "POST", "/api/courses/C1/confirm-start", {
                    "room_id": "R1", "at_minute": 3000, "station_id": "station-start",
                    "request_id": "start-c1-once",
                }))

        t1 = threading.Thread(target=door_station)
        t2 = threading.Thread(target=start_station)
        t1.start(); t2.start(); t1.join(); t2.join()

        by_kind = {kind: (status, body) for kind, status, body in outcomes}
        self.assertEqual(by_kind["door"][0], 200)
        self.assertEqual(by_kind["start"][0], 200)
        self.assertEqual(by_kind["door"][1]["door"]["state"], "open")
        self.assertEqual(by_kind["door"][1]["door"]["version"], 2)
        self.assertEqual(by_kind["start"][1]["actual"]["room_id"], "R1")

        # A repeated idempotent confirmation returns the same event.
        status, repeat = self.request("POST", "/api/doors/D12/confirm", {
            "state": "open", "at_minute": 3000, "station_id": "station-door",
            "request_id": "door-open-once",
        })
        self.assertEqual(status, 200)
        self.assertEqual(repeat["event"]["id"], by_kind["door"][1]["event"]["id"])
        self.assertEqual(self.service.get_door("D12")["version"], 2)

        # Duplicate actual start without a new idempotency key is rejected and
        # does not create a second active record.
        status, duplicate = self.request("POST", "/api/courses/C1/confirm-start", {
            "room_id": "R1", "at_minute": 3001, "station_id": "station-start-2",
        })
        self.assertEqual(status, 409)
        self.assertEqual(duplicate["error"]["code"], "START_ALREADY_CONFIRMED")
        self.assertEqual(len(self.service.get_course("C1")["actuals"]), 1)

        status, plan = self.request("POST", "/api/plans/generate", {"now": 3000})
        self.assertEqual(status, 200)
        self.assertEqual(plan["status"], "executable", json.dumps(plan, ensure_ascii=False)[:2000])
        self.assertTrue(any(a["state"] == "actual" and a["course_id"] == "C1"
                            for a in plan["assignments"]))

    def test_route_catalog_and_404(self):
        status, catalog = self.request("GET", "/api")
        self.assertEqual(status, 200)
        self.assertIn("endpoints", catalog)
        status, missing = self.request("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "ROUTE_NOT_FOUND")

        # Prefix-less compatibility aliases.
        status, courses = self.request("GET", "/courses")
        self.assertEqual(status, 200)
        self.assertEqual([c["id"] for c in courses["courses"]], ["C1"])
        status, plan = self.request("POST", "/solve", {"now": 3000})
        self.assertEqual(status, 200)
        self.assertEqual(plan["status"], "executable")


if __name__ == "__main__":
    unittest.main(verbosity=2)
