"""Tests for the semester fee settlement subsystem.

Covers the billing rules from the task brief:
* integer-fen prices, non-overlapping half-open periods;
* presence-union ∩ confirmed stage span, period-boundary splitting and
  out-of-period exclusion; pending stages and empty (withdrawn) groups;
* semester-global family subsidy allocation with the required tie order;
* immutable original bills + evidence snapshots + reconciliation deltas;
* receipt/refund balance rules, per-receipt cumulative refund caps and
  reversal after corrections;
* HTTP request-id idempotency / key reuse rejection and concurrent writes;
* restart persistence; and the rerunnable example script.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from music_scheduler.billing import compute_ledger  # noqa: E402
from music_scheduler.errors import ApiError  # noqa: E402
from music_scheduler.http_server import make_handler  # noqa: E402
from music_scheduler.service import Service  # noqa: E402


class BillingTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.service = Service(self.state_path)
        self.service.set_clock({"now": 900})

    def tearDown(self):
        self.tmp.cleanup()

    # -- setup helpers -----------------------------------------------------
    def add_room(self, room_id="R1", equipment="piano"):
        self.service.create_room({"id": room_id, "name": room_id,
                                  "equipment_types": [equipment]})

    def add_course(self, course_id="C1", room_id="R1", *, price=10,
                   eligible=True, phases=None, window=(1000, 1200),
                   transition_minutes=0, request_prefix="t"):
        phases = phases or [{"name": "阶段1", "duration_minutes": 60,
                             "max_external_noise": 100}]
        self.service.create_course({
            "id": course_id, "name": f"课程-{course_id}",
            "window_start": window[0], "window_end": window[1],
            "duration_minutes": sum(p["duration_minutes"] for p in phases),
            "equipment_type": "piano", "reachable_room_ids": [room_id],
            "max_source_level": 100, "transition_minutes": transition_minutes,
            "phases": phases,
        })
        self.service.billing_upsert_price({
            "course_id": course_id, "unit_price_cents": price,
            "subsidy_eligible": eligible, "request_id": f"{request_prefix}-price-{course_id}"})

    def add_family_student(self, family_id="F1", student_id="S1", subsidy=0,
                           family_name=None):
        self.service.billing_create_family({
            "id": family_id, "name": family_name or f"家庭-{family_id}",
            "subsidy_cents": subsidy, "request_id": f"req-fam-{family_id}"})
        self.service.billing_create_student({
            "id": student_id, "name": f"学员-{student_id}",
            "family_id": family_id, "request_id": f"req-stu-{student_id}"})

    def enroll(self, student_id, course_id, *, eligible=None):
        payload = {"student_id": student_id, "course_id": course_id,
                   "request_id": f"req-enr-{student_id}-{course_id}"}
        if eligible is not None:
            payload["subsidy_eligible"] = eligible
        self.service.billing_create_enrollment(payload)

    def add_period(self, period_id="P1", start=1000, end=1100, name=None):
        self.service.billing_create_period({
            "id": period_id, "name": name or f"账期-{period_id}",
            "start": start, "end": end, "request_id": f"req-per-{period_id}"})

    def confirm_stage(self, course_id, phase_index, room_id, start, end,
                       request_id=None):
        self.service.confirm_start(course_id, {
            "room_id": room_id, "at_minute": start,
            "station_id": "duty", "request_id": request_id or f"start-{course_id}-{phase_index}"})
        self.service.confirm_end(course_id, {
            "phase_index": phase_index, "ended_at": end,
            "station_id": "duty", "request_id": request_id or f"end-{course_id}-{phase_index}"})

    def register_attendance(self, student_id, course_id, phase_index, intervals,
                             request_id, **extra):
        payload = {"student_id": student_id, "course_id": course_id,
                   "phase_index": phase_index, "intervals": intervals,
                   "request_id": request_id, "station_id": "teacher"}
        payload.update(extra)
        return self.service.billing_upsert_attendance(payload)

    def assessment_rows(self, family_id="F1"):
        result = self.service.billing_assessment({"family_id": family_id})
        return result["families"][0]["periods"], result["families"][0]


class CoreBillingTests(BillingTestBase):

    def test_full_story_two_bills_correction_shifts_subsidy_to_second_period(self):
        # Mirrors examples/billing_demo.py numbers at the service layer.
        self.add_room("R-PIANO")
        self.add_room("R-VIOLIN", equipment="violin")
        self.add_course("C-PIANO", "R-PIANO", price=10, eligible=True,
                        window=(1000, 1120), request_prefix="demo")
        self.add_course("C-VIOLIN", "R-VIOLIN", price=10, eligible=True,
                        window=(1000, 1120), request_prefix="demo")
        self.add_period("P1", 1000, 1060)
        self.add_period("P2", 1060, 1120)
        self.add_family_student("F-WANG", "S-MING", subsidy=500)
        self.enroll("S-MING", "C-PIANO")
        self.enroll("S-MING", "C-VIOLIN")
        self.confirm_stage("C-PIANO", 0, "R-PIANO", 1000, 1060)
        self.confirm_stage("C-VIOLIN", 0, "R-VIOLIN", 1060, 1120)
        self.register_attendance("S-MING", "C-PIANO", 0,
                                [{"start": 1000, "end": 1060}], "att-p1-v1")
        self.register_attendance("S-MING", "C-VIOLIN", 0,
                                [{"start": 1060, "end": 1120}], "att-p2-v1")

        self.service.set_clock({"now": 1125})
        bill_p1 = self.service.billing_issue_bill(
            {"family_id": "F-WANG", "period_id": "P1", "request_id": "bill-p1"})["bill"]
        bill_p2 = self.service.billing_issue_bill(
            {"family_id": "F-WANG", "period_id": "P2", "request_id": "bill-p2"})["bill"]
        self.assertEqual(bill_p1["totals"],
                         {"minutes": 60, "fragment_count": 1, "gross_cents": 600,
                          "subsidy_cents": 500, "net_cents": 100})
        self.assertEqual(bill_p2["totals"],
                         {"minutes": 60, "fragment_count": 1, "gross_cents": 600,
                          "subsidy_cents": 0, "net_cents": 600})

        self.service.billing_register_payment({"family_id": "F-WANG", "period_id": "P1",
                                               "kind": "receipt", "amount_cents": 100,
                                               "id": "RCP-P1", "request_id": "pay-p1"})
        self.service.billing_register_payment({"family_id": "F-WANG", "period_id": "P2",
                                               "kind": "receipt", "amount_cents": 600,
                                               "id": "RCP-P2", "request_id": "pay-p2"})

        # Correct the earlier period: 60 -> 30 minutes.
        self.register_attendance("S-MING", "C-PIANO", 0,
                                 [{"start": 1000, "end": 1030}], "att-p1-v2")

        rec_p2 = self.service.billing_reconcile_bill(bill_p2["id"])["reconciliation"]
        self.assertEqual(rec_p2["current_totals"]["subsidy_cents"], 200)
        self.assertEqual(rec_p2["current_totals"]["net_cents"], 400)
        self.assertEqual(rec_p2["delta"]["net_cents"], -200)
        self.assertEqual(rec_p2["balance_cents"], -200)
        self.assertIn(("attendance_corrected", "S-MING::C-PIANO::phase0"),
                      {(c["kind"], c.get("group_key")) for c in rec_p2["changes"]})

        rec_p1 = self.service.billing_reconcile_bill(bill_p1["id"])["reconciliation"]
        self.assertEqual(rec_p1["current_totals"]["net_cents"], 0)
        self.assertEqual(rec_p1["balance_cents"], -100)

        # Original bills are untouched snapshots.
        self.assertEqual(self.service.billing_get_bill(bill_p1["id"])["bill"]["totals"]
                         ["net_cents"], 100)
        self.assertEqual(self.service.billing_get_bill(bill_p2["id"])["bill"]["totals"]
                         ["net_cents"], 600)

        # Refunds against the original receipts settle both periods.
        rf2 = self.service.billing_register_refund({
            "family_id": "F-WANG", "period_id": "P2", "amount_cents": 200,
            "source_payment_id": "RCP-P2", "id": "RFD-P2", "request_id": "ref-p2"})
        self.assertEqual(rf2["ledger"]["balance_cents"], 0)
        rf1 = self.service.billing_register_refund({
            "family_id": "F-WANG", "period_id": "P1", "amount_cents": 100,
            "source_payment_id": "RCP-P1", "id": "RFD-P1", "request_id": "ref-p1"})
        self.assertEqual(rf1["ledger"]["balance_cents"], 0)

        # Restart from the JSON file and continue auditing.
        reopened = Service(self.state_path)
        self.assertEqual(set(reopened.state["billing_bills"]),
                         {bill_p1["id"], bill_p2["id"]})
        result = reopened.billing_assessment({"family_id": "F-WANG"})
        by_period = {r["period_id"]: r for r in result["families"][0]["periods"]}
        self.assertEqual((by_period["P1"]["net_cents"], by_period["P1"]["balance_cents"]),
                         (0, 0))
        self.assertEqual((by_period["P2"]["subsidy_cents"],
                          by_period["P2"]["net_cents"],
                          by_period["P2"]["balance_cents"]), (200, 400, 0))

    def test_union_intersection_split_and_outside_minutes(self):
        self.add_room()
        self.add_course("C1", "R1", price=10, window=(900, 1300),
                         phases=[{"duration_minutes": 100, "max_external_noise": 100}])
        self.add_period("PA", 1000, 1030)
        self.add_period("PB", 1030, 1060)
        # No period covers [1060, 1120): the last clipped piece is out of book.
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C1")
        self.confirm_stage("C1", 0, "R1", 1000, 1100)
        # Overlapping/touching intervals must be unioned before intersection.
        intervals = [
            {"start": 990, "end": 1010},   # clipped to stage -> [1000,1010)
            {"start": 1005, "end": 1012},   # merges with the previous union
            {"start": 1010, "end": 1020},   # merges -> union [990,1020)
            {"start": 1025, "end": 1035},   # crosses the PA/PB boundary 1030
            {"start": 1040, "end": 1045},   # PB
            {"start": 1090, "end": 1130},   # clipped by stage end 1100; outside periods
        ]
        result = self.register_attendance("S1", "C1", 0, intervals, "att-geo-1")
        pieces = {(f["period_id"], f["start"], f["end"]): f["minutes"]
                  for f in result["current_fragments"]}
        self.assertEqual(pieces, {
            ("PA", 1000, 1020): 20,
            ("PA", 1025, 1030): 5,
            ("PB", 1030, 1035): 5,
            ("PB", 1040, 1045): 5,
        })
        ledger = compute_ledger(self.service.state)
        cov = next(c for c in ledger["coverage"] if c["group_key"] ==
                  "S1::C1::phase0")
        self.assertEqual(cov["clipped_minutes"], 45)   # 20+10+5+10
        self.assertEqual(cov["billed_minutes"], 35)    # 20+5+5+5
        self.assertEqual(cov["outside_period_minutes"], 10)
        rows, _ = self.assessment_rows()
        by_period = {r["period_id"]: r for r in rows}
        self.assertEqual(by_period["PA"]["minutes"], 25)
        self.assertEqual(by_period["PA"]["gross_cents"], 250)
        self.assertEqual(by_period["PB"]["minutes"], 10)
        self.assertEqual(by_period["PB"]["gross_cents"], 100)

    def test_pending_stage_excluded_empty_group_withdraws_and_correction(self):
        self.add_room()
        self.add_course("C1", "R1", price=10)
        self.add_period("P1", 1000, 1100)
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C1")
        # Start confirmed but end missing -> stage pending, nothing billed.
        self.service.confirm_start("C1", {"room_id": "R1", "at_minute": 1000,
                                           "request_id": "start-only"})
        att = self.register_attendance("S1", "C1", 0,
                                       [{"start": 1000, "end": 1060}], "att-pending")
        self.assertEqual(att["current_fragments"], [])
        self.assertTrue(any(s["reason"] == "STAGE_END_NOT_CONFIRMED"
                            for s in att["skipped"]))
        rows, _ = self.assessment_rows()
        self.assertEqual(sum(r["minutes"] for r in rows), 0)

        # Completing the stage brings the evidence into the current assessment.
        self.service.confirm_end("C1", {"phase_index": 0, "ended_at": 1060,
                                         "request_id": "end-late"})
        rows, _ = self.assessment_rows()
        self.assertEqual(rows[0]["minutes"], 60)
        self.assertEqual(rows[0]["net_cents"], 600)

        # Whole-group correction to empty withdraws the attendance.
        withdrawn = self.register_attendance("S1", "C1", 0, [], "att-withdraw")
        self.assertTrue(withdrawn["withdrawn"])
        self.assertEqual(withdrawn["group"]["status"], "withdrawn")
        self.assertEqual(withdrawn["current_fragments"], [])
        rows, _ = self.assessment_rows()
        self.assertEqual(rows[0]["minutes"], 0)
        # Correction history is retained.
        history = self.service.state["billing_attendance"]["S1::C1::phase0"]["history"]
        self.assertEqual([h["revision"] for h in history], [1, 2])

    def test_subsidy_ordering_tie_breakers_and_shared_pool(self):
        # All fragments start at minute 1000, 10 minutes at 10 fen/min = 100 fen.
        # Order must be (course_id, phase_index, student_id):
        #   C-AAA phase0 student S-9  -> rank 1 (gets the 25 fen subsidy)
        #   C-AAA phase1 student S-1  -> rank 2
        #   C-ZZZ phase0 student S-1  -> rank 3
        self.add_room("R-AAA", "piano")
        self.add_room("R-ZZZ", "piano")
        self.add_course("C-AAA", "R-AAA", price=10, eligible=True,
                        phases=[{"duration_minutes": 10, "max_external_noise": 100,
                                 "transition_allowed": True},
                                {"duration_minutes": 10, "max_external_noise": 100}],
                        window=(1000, 1200), request_prefix="tie")
        self.add_course("C-ZZZ", "R-ZZZ", price=10, eligible=True,
                        window=(1000, 1200), request_prefix="tie")
        self.add_period("P1", 1000, 1100)
        self.add_family_student("F1", "S-1", subsidy=25)
        self.service.billing_create_student({"id": "S-9", "name": "学员-S9",
                                            "family_id": "F1", "request_id": "req-stu-S9"})
        self.enroll("S-1", "C-AAA")
        self.enroll("S-9", "C-AAA")
        self.enroll("S-1", "C-ZZZ")

        # Seed two confirmed C-AAA phase stages with the same span (the billing
        # engine consumes the duty-confirmed actual records).
        actuals = self.service.state["phase_actuals"]
        actuals.setdefault("C-AAA", {})
        for idx in (0, 1):
            actuals["C-AAA"][str(idx)] = {
                "id": f"ACT-AAA-{idx}", "course_id": "C-AAA", "phase_index": idx,
                "room_id": "R-AAA", "started_at": 1000, "expected_end": 1010,
                "ended_at": 1010, "status": "ended",
                "start_event_id": f"EVT-A{idx}", "end_event_id": f"EVT-E{idx}"}
        self.service.state["phase_actuals"]["C-ZZZ"] = {"0": {
            "id": "ACT-ZZZ-0", "course_id": "C-ZZZ", "phase_index": 0,
            "room_id": "R-ZZZ", "started_at": 1000, "expected_end": 1010,
            "ended_at": 1010, "status": "ended"}}
        self.service._write_unlocked()

        self.register_attendance("S-9", "C-AAA", 0,
                                 [{"start": 1000, "end": 1010}], "tie-a")
        self.register_attendance("S-1", "C-AAA", 1,
                                 [{"start": 1000, "end": 1010}], "tie-b")
        self.register_attendance("S-1", "C-ZZZ", 0,
                                 [{"start": 1000, "end": 1010}], "tie-c")

        _, family = self.assessment_rows("F1")
        trace = family["allocation_trace"]
        order = [(t["course_id"], t["phase_index"], t["student_id"],
                  t["subsidy_allocated_cents"]) for t in trace]
        self.assertEqual(order, [
            ("C-AAA", 0, "S-9", 25),
            ("C-AAA", 1, "S-1", 0),
            ("C-ZZZ", 0, "S-1", 0),
        ])
        row = family["periods"][0]
        self.assertEqual(row["gross_cents"], 300)
        self.assertEqual(row["subsidy_cents"], 25)
        self.assertEqual(row["net_cents"], 275)
        self.assertEqual(family["subsidy_remaining_cents"], 0)

    def test_transition_confirmed_boundary_closes_previous_stage(self):
        self.add_room("R1")
        self.add_course("C-SEQ", "R1", price=10, eligible=True,
                        phases=[{"name": "p0", "duration_minutes": 30,
                                  "max_external_noise": 100, "transition_allowed": True},
                                 {"name": "p1", "duration_minutes": 30,
                                  "max_external_noise": 100}],
                        window=(2000, 2200), request_prefix="seq")
        self.add_period("Q1", 2000, 2100)
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C-SEQ")
        self.service.confirm_start("C-SEQ", {"room_id": "R1", "at_minute": 2000,
                                             "request_id": "seq-start"})
        # Same-room transition at the phase boundary closes phase 0 at 2030
        # and opens phase 1 at 2030.
        moved = self.service.confirm_transition("C-SEQ", {
            "from_phase_index": 0, "to_phase_index": 1, "to_room_id": "R1",
            "arrived_at": 2030, "station_id": "duty", "request_id": "seq-move"})
        self.assertEqual(moved["previous_actual"]["ended_at"], 2030)
        self.assertEqual(moved["actual"]["started_at"], 2030)
        self.service.confirm_end("C-SEQ", {"phase_index": 1, "ended_at": 2060,
                                           "request_id": "seq-end"})
        self.register_attendance("S1", "C-SEQ", 0,
                                 [{"start": 2000, "end": 2030}], "seq-att-0")
        self.register_attendance("S1", "C-SEQ", 1,
                                 [{"start": 2030, "end": 2060}], "seq-att-1")
        rows, _ = self.assessment_rows()
        self.assertEqual(rows[0]["minutes"], 60)
        self.assertEqual(rows[0]["gross_cents"], 600)
        keys = sorted((f["phase_index"], f["start"], f["end"])
                      for f in rows[0]["fragments"])
        self.assertEqual(keys, [(0, 2000, 2030), (1, 2030, 2060)])

    def test_bill_issue_guard_and_single_original_bill(self):
        self.add_room()
        self.add_course()
        self.add_period("P1", 1000, 1100)
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C1")
        self.confirm_stage("C1", 0, "R1", 1000, 1060)
        self.register_attendance("S1", "C1", 0, [{"start": 1000, "end": 1060}], "att1")

        # Clock still inside the period -> cannot issue.
        self.service.set_clock({"now": 1059})
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_issue_bill(
                {"family_id": "F1", "period_id": "P1", "request_id": "bill-early"})
        self.assertEqual(ctx.exception.code, "PERIOD_NOT_CLOSED")

        self.service.set_clock({"now": 1100})  # boundary equality counts as closed
        bill = self.service.billing_issue_bill(
            {"family_id": "F1", "period_id": "P1", "id": "BILL-1",
             "request_id": "bill-1"})["bill"]
        self.assertEqual(bill["totals"]["net_cents"], 600)
        with self.assertRaises(ApiError) as ctx2:
            self.service.billing_issue_bill(
                {"family_id": "F1", "period_id": "P1", "request_id": "bill-2"})
        self.assertEqual(ctx2.exception.code, "BILL_ALREADY_ISSUED")
        # Unknown family/period.
        with self.assertRaises(ApiError) as ctx3:
            self.service.billing_issue_bill(
                {"family_id": "NOPE", "period_id": "P1", "request_id": "bill-x"})
        self.assertEqual(ctx3.exception.status, 404)

    def test_payment_balance_and_source_receipt_caps(self):
        self.add_room()
        self.add_course(price=100)  # 5 minutes -> 500 fen
        self.add_period("P1", 1000, 2000)
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C1")
        self.confirm_stage("C1", 0, "R1", 1000, 1005)
        self.register_attendance("S1", "C1", 0, [{"start": 1000, "end": 1005}], "att")
        self.service.set_clock({"now": 2000})
        bill = self.service.billing_issue_bill(
            {"family_id": "F1", "period_id": "P1", "request_id": "bill"})["bill"]
        self.assertEqual(bill["totals"]["net_cents"], 500)

        # No bill for another period -> payments rejected there (setup a period).
        self.add_period("P2", 2000, 3000)
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_payment(
                {"family_id": "F1", "period_id": "P2", "amount_cents": 10,
                 "request_id": "pay-no-bill"})
        self.assertEqual(ctx.exception.code, "BILL_NOT_ISSUED")

        # Receipt larger than the receivable is refused.
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_payment(
                {"family_id": "F1", "period_id": "P1", "kind": "receipt",
                 "amount_cents": 501, "request_id": "pay-too-big"})
        self.assertEqual(ctx.exception.code, "PAYMENT_EXCEEDS_RECEIVABLE")
        # Two receipts splitting the 500.
        self.service.billing_register_payment(
            {"family_id": "F1", "period_id": "P1", "kind": "receipt",
             "amount_cents": 100, "id": "RCP-A", "request_id": "pay-a"})
        self.service.billing_register_payment(
            {"family_id": "F1", "period_id": "P1", "kind": "receipt",
             "amount_cents": 400, "id": "RCP-B", "request_id": "pay-b"})
        # Balance now zero -> another receipt refused.
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_payment(
                {"family_id": "F1", "period_id": "P1", "kind": "receipt",
                 "amount_cents": 1, "request_id": "pay-zero"})
        self.assertEqual(ctx.exception.code, "NO_RECEIVABLE_BALANCE")

        # Correction halves the fee to 200 (2 minutes * 100).
        self.register_attendance("S1", "C1", 0,
                                 [{"start": 1000, "end": 1002}],
                                 "att-correct")
        rec = self.service.billing_reconcile_bill(bill["id"])["reconciliation"]
        self.assertEqual(rec["current_totals"]["net_cents"], 200)  # 2 min * 100
        self.assertEqual(rec["balance_cents"], -300)              # 200 - 500

        # Refund referencing an unknown / foreign receipt is 404.
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_refund(
                {"family_id": "F1", "period_id": "P1", "amount_cents": 10,
                 "source_payment_id": "RCP-NOPE", "request_id": "ref-bad"})
        self.assertEqual(ctx.exception.status, 404)

        # Source RCP-A is 100: refund 100 against it exhausts its cap.
        self.service.billing_register_refund(
            {"family_id": "F1", "period_id": "P1", "amount_cents": 100,
             "source_payment_id": "RCP-A", "id": "RFD-A1", "request_id": "ref-a1"})
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_refund(
                {"family_id": "F1", "period_id": "P1", "amount_cents": 1,
                 "source_payment_id": "RCP-A", "request_id": "ref-a2"})
        self.assertEqual(ctx.exception.code, "REFUND_EXCEEDS_SOURCE_RECEIPT")
        # Current refundable balance after RFD-A1: assessed 200 - net(500-100=400) = -200.
        # Refund 200 against RCP-B (cap 400) settles.
        rf = self.service.billing_register_refund(
            {"family_id": "F1", "period_id": "P1", "amount_cents": 200,
             "source_payment_id": "RCP-B", "id": "RFD-B1", "request_id": "ref-b1"})
        self.assertEqual(rf["ledger"]["balance_cents"], 0)
        # Nothing left to refund.
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_refund(
                {"family_id": "F1", "period_id": "P1", "amount_cents": 1,
                 "source_payment_id": "RCP-B", "request_id": "ref-b2"})
        self.assertEqual(ctx.exception.code, "NO_REFUNDABLE_BALANCE")

    def test_refund_cannot_exceed_current_refundable_even_with_source_headroom(self):
        self.add_room()
        self.add_course(price=10)
        self.add_period("P1", 1000, 2000)
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C1")
        self.confirm_stage("C1", 0, "R1", 1000, 1100)
        self.register_attendance("S1", "C1", 0, [{"start": 1000, "end": 1100}], "att")
        self.service.set_clock({"now": 2000})
        self.service.billing_issue_bill(
            {"family_id": "F1", "period_id": "P1", "request_id": "bill"})
        self.service.billing_register_payment(
            {"family_id": "F1", "period_id": "P1", "kind": "receipt",
             "amount_cents": 1000, "id": "RCP-1", "request_id": "pay"})
        # Correct to 60 minutes -> assessed 600, balance -400.
        self.register_attendance("S1", "C1", 0, [{"start": 1000, "end": 1060}], "att-v2")
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_register_refund(
                {"family_id": "F1", "period_id": "P1", "amount_cents": 401,
                 "source_payment_id": "RCP-1", "request_id": "ref-too-big"})
        self.assertEqual(ctx.exception.code, "REFUND_EXCEEDS_REFUNDABLE")
        self.service.billing_register_refund(
            {"family_id": "F1", "period_id": "P1", "amount_cents": 400,
             "source_payment_id": "RCP-1", "request_id": "ref-ok"})
        payments = self.service.billing_list_payments({"family_id": "F1"})["payments"]
        self.assertEqual(len(payments), 2)  # one receipt + one refund

    def test_write_requires_request_id(self):
        with self.assertRaises(ApiError) as ctx:
            self.service.billing_create_family({"id": "F9", "subsidy_cents": 1})
        self.assertEqual(ctx.exception.code, "REQUEST_ID_REQUIRED")

    def test_concurrent_service_writes_keep_one_bill_and_valid_payments(self):
        self.add_room()
        self.add_course(price=100)  # 5 min -> 500
        self.add_period("P1", 1000, 2000)
        self.add_family_student(subsidy=0)
        self.enroll("S1", "C1")
        self.confirm_stage("C1", 0, "R1", 1000, 1005)
        self.register_attendance("S1", "C1", 0, [{"start": 1000, "end": 1005}], "att")
        self.service.set_clock({"now": 2000})

        # Concurrent bill issuance for the same family/period: exactly one wins.
        outcomes: list[tuple[str, str]] = []
        barrier = threading.Barrier(4)

        def issue(i):
            barrier.wait()
            try:
                self.service.billing_issue_bill({
                    "family_id": "F1", "period_id": "P1",
                    "request_id": f"concurrent-bill-{i}"})
                outcomes.append(("ok", f"b{i}"))
            except ApiError as exc:
                outcomes.append(("err", exc.code))

        threads = [threading.Thread(target=issue, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for kind, _ in outcomes if kind == "ok"), 1)
        self.assertEqual(sum(1 for kind, code in outcomes if code == "BILL_ALREADY_ISSUED"), 3)
        self.assertEqual(len(self.service.state["billing_bills"]), 1)

        # Ten concurrent 100-fen receipts against a 500-fen balance: exactly 5 land.
        pay_outcomes: list[str] = []
        barrier2 = threading.Barrier(10)

        def pay(i):
            barrier2.wait()
            try:
                self.service.billing_register_payment({
                    "family_id": "F1", "period_id": "P1", "kind": "receipt",
                    "amount_cents": 100, "id": f"RCP-C{i}",
                    "request_id": f"concurrent-pay-{i}"})
                pay_outcomes.append("ok")
            except ApiError as exc:
                pay_outcomes.append(exc.code)

        threads = [threading.Thread(target=pay, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(pay_outcomes.count("ok"), 5, pay_outcomes)
        self.assertEqual(pay_outcomes.count("PAYMENT_EXCEEDS_RECEIVABLE")
                         + pay_outcomes.count("NO_RECEIVABLE_BALANCE"), 5)
        summary = self.service.billing_list_payments({"family_id": "F1", "kind": "receipt"})
        self.assertEqual(len(summary["payments"]), 5)
        ledger = self.service.billing_ledger({"family_id": "F1", "period_id": "P1"})
        self.assertEqual(ledger["balance_cents"], 0)


class HttpBillingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "http-state.json"
        self.service = Service(self.state_path)
        self.service.set_clock({"now": 2000})
        # Minimal billed scenario: 5 minutes * 100 fen = 500, no subsidy.
        self.service.create_room({"id": "R1", "equipment_types": ["piano"]})
        self.service.create_course({
            "id": "C1", "name": "钢琴", "window_start": 1000, "window_end": 3000,
            "duration_minutes": 5, "equipment_type": "piano",
            "reachable_room_ids": ["R1"], "max_source_level": 10,
            "phases": [{"duration_minutes": 5, "max_external_noise": 100}]})
        self.service.billing_upsert_price({"course_id": "C1", "unit_price_cents": 100,
                                           "subsidy_eligible": False, "request_id": "price"})
        self.service.billing_create_period({"id": "P1", "start": 1000, "end": 2000,
                                            "request_id": "period"})
        self.service.billing_create_family({"id": "F1", "name": "家庭",
                                             "subsidy_cents": 0, "request_id": "family"})
        self.service.billing_create_student({"id": "S1", "family_id": "F1",
                                             "request_id": "student"})
        self.service.billing_create_enrollment({"student_id": "S1", "course_id": "C1",
                                                 "request_id": "enroll"})
        self.service.confirm_start("C1", {"room_id": "R1", "at_minute": 1000,
                                           "request_id": "start"})
        self.service.confirm_end("C1", {"phase_index": 0, "ended_at": 1005,
                                         "request_id": "end"})
        self.service.billing_upsert_attendance({
            "student_id": "S1", "course_id": "C1", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 1005}], "request_id": "att"})
        self.service.billing_issue_bill({"family_id": "F1", "period_id": "P1",
                                          "request_id": "bill"})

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

    def test_http_request_id_replay_and_key_reuse(self):
        body = {"family_id": "F1", "period_id": "P1", "kind": "receipt",
                "amount_cents": 100, "id": "RCP-HTTP-1", "request_id": "http-pay-1"}
        status, first = self.request("POST", "/api/billing/payments", body)
        self.assertEqual(status, 200, first)
        self.assertEqual(first["payment"]["id"], "RCP-HTTP-1")
        # Exact resend returns the first accepted result, no duplicate payment.
        status, replay = self.request("POST", "/api/billing/payments", body)
        self.assertEqual(status, 200)
        self.assertEqual(replay["payment"]["id"], "RCP-HTTP-1")
        self.assertEqual(len(self.service.billing_list_payments(
            {"family_id": "F1"})["payments"]), 1)
        # Same request number with changed content is rejected.
        changed = dict(body, amount_cents=200)
        status, conflict = self.request("POST", "/api/billing/payments", changed)
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_REUSED")
        # Idempotency-Key header works too.
        status, hdr_body = self.request("POST", "/api/billing/payments", {
            "family_id": "F1", "period_id": "P1", "kind": "receipt",
            "amount_cents": 100, "id": "RCP-HTTP-2"},
            headers={"Idempotency-Key": "header-key-1"})
        self.assertEqual(status, 200, hdr_body)
        status, replay_hdr = self.request("POST", "/api/billing/payments", {
            "family_id": "F1", "period_id": "P1", "kind": "receipt",
            "amount_cents": 100, "id": "RCP-HTTP-2"},
            headers={"Idempotency-Key": "header-key-1"})
        self.assertEqual(status, 200)
        self.assertEqual(replay_hdr["payment"]["id"], "RCP-HTTP-2")

    def test_http_concurrent_same_request_id_single_effect(self):
        barrier = threading.Barrier(2)
        results = []

        def send():
            barrier.wait()
            status, body = self.request("POST", "/api/billing/payments", {
                "family_id": "F1", "period_id": "P1", "kind": "receipt",
                "amount_cents": 500, "id": "RCP-RACE", "request_id": "race-pay"})
            results.append((status, body.get("payment", {}).get("id"),
                             (body.get("error") or {}).get("code")))

        threads = [threading.Thread(target=send) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(r[0] for r in results), [200, 200], results)
        self.assertEqual({r[1] for r in results}, {"RCP-RACE"})
        self.assertEqual(len(self.service.billing_list_payments(
            {"family_id": "F1", "kind": "receipt"})["payments"]), 1)

    def test_http_billing_routes_and_reconciliation(self):
        status, overview = self.request("GET", "/api/billing")
        self.assertEqual(status, 200)
        self.assertEqual(overview["counts"]["bills"], 1)
        status, assessment = self.request(
            "GET", "/api/billing/assessment?family_id=F1&period_id=P1")
        self.assertEqual(status, 200)
        row = assessment["families"][0]["periods"][0]
        self.assertEqual(row["net_cents"], 500)
        self.assertEqual(row["balance_cents"], 500)
        bill_id = self.service.billing_list_bills({"family_id": "F1"})["bills"][0]["id"]
        status, rec = self.request("GET", f"/api/billing/bills/{bill_id}/reconciliation")
        self.assertEqual(status, 200)
        self.assertEqual(rec["reconciliation"]["balance_cents"], 500)
        # Prefix-less alias.
        status, periods = self.request("GET", "/billing/periods")
        self.assertEqual(status, 200)
        self.assertEqual([p["id"] for p in periods["periods"]], ["P1"])

    def test_http_query_endpoints_and_aliases(self):
        status, families = self.request("GET", "/api/billing/families")
        self.assertEqual(status, 200)
        self.assertEqual([f["id"] for f in families["families"]], ["F1"])
        status, students = self.request("GET", "/api/billing/students?family_id=F1")
        self.assertEqual(status, 200)
        self.assertEqual([s["id"] for s in students["students"]], ["S1"])
        status, enrollments = self.request("GET", "/api/billing/enrollments")
        self.assertEqual(status, 200)
        self.assertEqual(len(enrollments["enrollments"]), 1)
        status, price_book = self.request("GET", "/api/billing/price-book")
        self.assertEqual(status, 200)
        self.assertEqual(price_book["price_book"][0]["unit_price_cents"], 100)
        status, groups = self.request(
            "GET", "/api/billing/attendance?student_id=S1&course_id=C1&phase_index=0")
        self.assertEqual(status, 200)
        self.assertEqual(len(groups["attendance_groups"]), 1)
        self.assertTrue(groups["attendance_groups"][0]["stage"]["billable"])
        status, events = self.request("GET", "/api/billing/events?kind=bill_issued")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["kind"] == "bill_issued" for e in events["events"]))
        # POST /api/billing/bills is an issue alias; the bill already exists.
        status, conflict = self.request("POST", "/api/billing/bills", {
            "family_id": "F1", "period_id": "P1", "request_id": "alias-issue"})
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "BILL_ALREADY_ISSUED")
        # Receipt alias settles the open 500-fen balance.
        status, receipt = self.request("POST", "/api/billing/receipts", {
            "family_id": "F1", "period_id": "P1", "amount_cents": 500,
            "id": "RCP-ALIAS", "request_id": "alias-receipt"})
        self.assertEqual(status, 200, receipt)
        self.assertEqual(receipt["ledger"]["state"], "settled")
        # Refund alias with a bad source is a 404 routed through the alias.
        status, bad = self.request("POST", "/api/billing/refunds", {
            "family_id": "F1", "period_id": "P1", "amount_cents": 1,
            "source_payment_id": "MISSING", "request_id": "alias-refund-bad"})
        self.assertEqual(status, 404)
        self.assertEqual(bad["error"]["code"], "NOT_FOUND")


class ExampleScriptTests(unittest.TestCase):
    def test_rerunnable_demo_script_passes(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "billing_demo.py")],
            cwd=str(ROOT), capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0,
                         f"demo failed:\nSTDOUT:\n{proc.stdout[-4000:]}\n"
                         f"STDERR:\n{proc.stderr[-4000:]}")
        self.assertIn("BILLING DEMO OK", proc.stdout)
        self.assertIn("-2.00 元", proc.stdout)
        self.assertIn("attendance_corrected", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
