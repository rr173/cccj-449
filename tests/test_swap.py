"""Tests for the mid-term class-swap invitation subsystem.

Covers the swap rules from the task brief:
* session registration: participating-class capacities, unified switch
  minute, starting headcount within capacity, one seat per student;
* applications: one pending application per student, ordered preferences,
  ordinary enrollment still bounded by capacity and the one-seat rule;
* invitation batches: exact max-count selection with registration-order
  and preference-order tie-breaks, ring swaps between full classes;
* group lifecycle: fixed members/destinations/deadline, all-agree closes,
  rejection/expiry voids, rejecter's application exits, others keep their
  registration order, closed destinations never rewritten;
* capacity safety: pending groups reserve arrivals only, seats a pending
  group may free stay reserved for that group, several groups may be
  pending at once, one student in at most one group;
* billing: settlement follows the enrollment effective at each minute,
  backfilled pre-switch attendance finds the old enrollment, cross-switch
  intervals only count seated portions, unclosed invitations create no
  billing eligibility, subsidy eligibility carries over;
* HTTP request-id idempotency, concurrent writes, restart persistence;
* the rerunnable example script.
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

from music_scheduler.errors import ApiError  # noqa: E402
from music_scheduler.http_server import make_handler  # noqa: E402
from music_scheduler.service import Service  # noqa: E402
from music_scheduler.swap import select_swap_assignment  # noqa: E402


class SwapTestBase(unittest.TestCase):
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
                   eligible=True, equipment="piano"):
        self.service.create_course({
            "id": course_id, "name": f"课程-{course_id}",
            "window_start": 1000, "window_end": 2000,
            "duration_minutes": 1000, "equipment_type": equipment,
            "reachable_room_ids": [room_id], "max_source_level": 100,
            "phases": [{"name": "阶段1", "duration_minutes": 1000,
                        "max_external_noise": 100}]})
        self.service.billing_upsert_price({
            "course_id": course_id, "unit_price_cents": price,
            "subsidy_eligible": eligible, "request_id": f"price-{course_id}"})

    def add_family_student(self, family_id, student_id, subsidy=0):
        self.service.billing_create_family({
            "id": family_id, "subsidy_cents": subsidy,
            "request_id": f"fam-{family_id}"})
        self.service.billing_create_student({
            "id": student_id, "family_id": family_id,
            "request_id": f"stu-{student_id}"})

    def enroll(self, student_id, course_id, *, eligible=None):
        payload = {"student_id": student_id, "course_id": course_id,
                   "request_id": f"enr-{student_id}-{course_id}"}
        if eligible is not None:
            payload["subsidy_eligible"] = eligible
        return self.service.billing_create_enrollment(payload)

    def confirm_stage(self, course_id, room_id, start=1000, end=2000):
        self.service.confirm_start(course_id, {
            "room_id": room_id, "at_minute": start,
            "request_id": f"start-{course_id}"})
        self.service.confirm_end(course_id, {
            "phase_index": 0, "ended_at": end,
            "request_id": f"end-{course_id}"})

    def make_session(self, classes, switch=1500, session_id="SWP1"):
        return self.service.swap_create_session({
            "id": session_id, "switch_minute": switch, "classes": classes,
            "request_id": f"session-{session_id}"})["session"]

    def apply(self, student_id, preferences, request_id=None, **extra):
        payload = {"student_id": student_id, "preferences": preferences,
                   "request_id": request_id or f"app-{student_id}"}
        payload.update(extra)
        return self.service.swap_create_application(payload)["application"]

    def issue(self, session_id="SWP1", request_id="issue-1", **extra):
        payload = {"request_id": request_id}
        payload.update(extra)
        return self.service.swap_issue_invitations(session_id, payload)

    def respond(self, group_id, student_id, decision, request_id=None, **extra):
        payload = {"student_id": student_id, "decision": decision,
                   "request_id": request_id or f"resp-{group_id}-{student_id}"}
        payload.update(extra)
        return self.service.swap_respond_invitation(group_id, payload)

    def assert_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(ApiError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code,
                         f"expected {code}, got {ctx.exception.code}: "
                         f"{ctx.exception.message}")
        return ctx.exception


class SessionCreationTests(SwapTestBase):
    def setUp(self):
        super().setUp()
        self.add_room("R-A")
        self.add_room("R-B")
        self.add_course("C-A", "R-A")
        self.add_course("C-B", "R-B")
        self.add_family_student("F1", "S1")
        self.add_family_student("F2", "S2")
        self.add_family_student("F3", "S3")

    def test_create_session_happy_path(self):
        self.enroll("S1", "C-A")
        session = self.make_session({"C-A": 2, "C-B": 1})
        self.assertEqual(session["status"], "open")
        counts = {c["course_id"]: (c["current_count"], c["capacity"])
                  for c in session["classes"]}
        self.assertEqual(counts, {"C-A": (1, 2), "C-B": (0, 1)})

    def test_headcount_must_be_within_capacity(self):
        self.enroll("S1", "C-A")
        self.enroll("S2", "C-A")
        self.enroll("S3", "C-A")
        self.assert_error("SWAP_CAPACITY_EXCEEDED",
                          self.make_session, {"C-A": 2, "C-B": 1})

    def test_one_student_one_seat_at_registration(self):
        # Enrollments predate the session, so the hook does not block them.
        self.enroll("S1", "C-A")
        self.enroll("S1", "C-B")
        self.assert_error("SWAP_STUDENT_DOUBLE_SEAT",
                          self.make_session, {"C-A": 2, "C-B": 2})

    def test_only_one_open_session(self):
        self.make_session({"C-A": 2})
        self.assert_error("SWAP_SESSION_ACTIVE",
                          self.make_session, {"C-B": 1}, session_id="SWP2")
        # After the switch minute the first session is done; a new one opens.
        self.service.set_clock({"now": 1500})
        session = self.make_session({"C-B": 1}, switch=1800, session_id="SWP2")
        self.assertEqual(session["status"], "open")

    def test_switch_minute_must_be_future(self):
        self.assert_error("BAD_REQUEST", self.make_session, {"C-A": 2}, switch=900)

    def test_unknown_course_rejected(self):
        self.assert_error("NOT_FOUND", self.make_session, {"C-ZZZ": 2})

    def test_session_id_reuse_rejected(self):
        self.make_session({"C-A": 2})
        self.service.set_clock({"now": 1500})
        self.assert_error("SWAP_SESSION_EXISTS",
                          self.make_session, {"C-A": 2}, session_id="SWP1")


class ApplicationTests(SwapTestBase):
    def setUp(self):
        super().setUp()
        self.add_room("R-A")
        self.add_room("R-B")
        self.add_room("R-C")
        self.add_course("C-A", "R-A")
        self.add_course("C-B", "R-B")
        self.add_course("C-C", "R-C")
        self.add_family_student("F1", "S1")
        self.add_family_student("F2", "S2")
        self.enroll("S1", "C-A")
        self.make_session({"C-A": 2, "C-B": 2, "C-C": 2})

    def test_not_enrolled_student_rejected(self):
        self.assert_error("SWAP_NOT_ENROLLED", self.apply, "S2", ["C-B"])

    def test_preference_validation(self):
        self.assert_error("BAD_REQUEST", self.apply, "S1", ["C-ZZZ"])
        self.assert_error("BAD_REQUEST", self.apply, "S1", ["C-A"])  # origin
        self.assert_error("BAD_REQUEST", self.apply, "S1", ["C-B", "C-B"])
        self.assert_error("BAD_REQUEST", self.apply, "S1", [])

    def test_one_pending_application_per_student(self):
        self.apply("S1", ["C-B"])
        self.assert_error("SWAP_APPLICATION_PENDING", self.apply, "S1", ["C-C"])

    def test_withdraw_then_reapply(self):
        app = self.apply("S1", ["C-B"])
        withdrawn = self.service.swap_withdraw_application(
            app["id"], {"request_id": "wd-1"})["application"]
        self.assertEqual(withdrawn["status"], "withdrawn")
        again = self.apply("S1", ["C-C"], request_id="app-S1-v2")
        self.assertEqual(again["status"], "pending")
        self.assertEqual(again["preferences"], ["C-C"])

    def test_explicit_origin_must_match(self):
        self.assert_error("SWAP_ORIGIN_MISMATCH", self.apply, "S1", ["C-B"],
                          from_course_id="C-B")
        app = self.apply("S1", ["C-B"], from_course_id="C-A")
        self.assertEqual(app["from_course_id"], "C-A")

    def test_application_requires_request_id(self):
        self.assert_error("REQUEST_ID_REQUIRED",
                          self.service.swap_create_application,
                          {"student_id": "S1", "preferences": ["C-B"]})


class SelectionUnitTests(unittest.TestCase):
    """Direct checks of the exact batch-selection optimizer."""

    @staticmethod
    def apps(*specs):
        return [{"from_course_id": origin, "preferences": list(prefs)}
                for origin, prefs in specs]

    def test_max_count_wins_over_registration_order(self):
        # Granting the earlier application (A->B) yields at most one swap;
        # skipping it allows the B<->C ring.  Count dominates order.
        apps = self.apps(("A", ["B"]), ("B", ["C"]), ("C", ["B"]))
        slack = {"A": 0, "B": 0, "C": 0}
        chosen = select_swap_assignment(apps, slack)
        self.assertEqual(chosen, [(1, "C"), (2, "B")])

    def test_registration_order_breaks_count_ties(self):
        # Only one of the two can take the single free seat in B.
        apps = self.apps(("A", ["B"]), ("A", ["B"]))
        chosen = select_swap_assignment(apps, {"A": 0, "B": 1})
        self.assertEqual(chosen, [(0, "B")])

    def test_preference_order_breaks_assignment_ties(self):
        apps = self.apps(("A", ["B", "C"]), ("D", ["C", "B"]))
        chosen = select_swap_assignment(apps, {"A": 0, "B": 1, "C": 1, "D": 0})
        self.assertEqual(chosen, [(0, "B"), (1, "C")])

    def test_ring_swap_with_zero_slack(self):
        apps = self.apps(("A", ["B"]), ("B", ["C"]), ("C", ["A"]))
        chosen = select_swap_assignment(apps, {"A": 0, "B": 0, "C": 0})
        self.assertEqual(sorted(chosen), [(0, "B"), (1, "C"), (2, "A")])

    def test_infeasible_returns_empty(self):
        apps = self.apps(("A", ["B"]))
        self.assertEqual(select_swap_assignment(apps, {"A": 0, "B": 0}), [])

    def test_longer_chain_beats_shorter_when_count_ties(self):
        # Two seats in D; chains through the ring must be ranked by count.
        apps = self.apps(("A", ["B"]), ("B", ["D"]), ("A", ["D"]))
        chosen = select_swap_assignment(apps, {"A": 0, "B": 0, "D": 2})
        self.assertEqual(len(chosen), 3)


class InvitationFlowTests(SwapTestBase):
    def setUp(self):
        super().setUp()
        self.add_room("R-A")
        self.add_room("R-B")
        self.add_room("R-C")
        self.add_course("C-A", "R-A")
        self.add_course("C-B", "R-B")
        self.add_course("C-C", "R-C")
        for i in range(1, 7):
            self.add_family_student(f"F{i}", f"S{i}")
        for sid, cid in (("S1", "C-A"), ("S2", "C-B"), ("S3", "C-A"),
                         ("S4", "C-B"), ("S5", "C-C")):
            self.enroll(sid, cid)
        self.make_session({"C-A": 2, "C-B": 2, "C-C": 2})

    def test_issue_selects_ring_and_second_preference(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        self.apply("S3", ["C-B", "C-C"])
        issued = self.issue()
        members = {m["student_id"]: (m["to_course_id"], m["preference_rank"])
                   for m in issued["group"]["members"]}
        self.assertEqual(members, {"S1": ("C-B", 0), "S2": ("C-A", 0),
                                   "S3": ("C-C", 1)})
        self.assertEqual(issued["group"]["confirm_deadline_minute"], 1500)
        # Everyone invited: no un-invited applications remain.
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-again")

    def test_deadline_must_not_exceed_switch_minute(self):
        self.apply("S1", ["C-B"])
        self.assert_error("SWAP_DEADLINE_INVALID", self.issue,
                          confirm_deadline_minute=1501)

    def test_pending_group_reserves_its_arrivals(self):
        # S1 A->C pending: C's last seat is reserved for the group, whatever
        # it later does (close or void).
        self.apply("S1", ["C-C"])
        self.issue()
        self.assert_error("SWAP_CAPACITY_EXCEEDED", self.enroll, "S6", "C-C")
        # A second batch cannot grab the same C seat.
        self.apply("S2", ["C-C"], request_id="app-S2")
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-2")
        # The A seat S1's pending group may free is not usable by others.
        self.apply("S4", ["C-A"], request_id="app-S4")
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-3")
        # Once the group CLOSES, S1's freed A seat is certain and a new
        # batch may use it; C stays full at the switch minute.
        group = self.service.swap_list_invitations(
            {"status": "pending"})["invitation_groups"][0]
        self.respond(group["id"], "S1", "accept")
        self.assert_error("SWAP_CAPACITY_EXCEEDED", self.enroll, "S6", "C-C")
        issued = self.issue(request_id="issue-4")
        members = {m["student_id"]: m["to_course_id"]
                   for m in issued["group"]["members"]}
        self.assertEqual(members, {"S4": "C-A"})

    def test_freed_seat_usable_within_same_group(self):
        # S1 A->B and S2 B->A in one group: the ring frees its own seats.
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        issued = self.issue()
        self.assertEqual(issued["selection"]["selected_count"], 2)

    def test_several_groups_pending_simultaneously(self):
        # S1 A->C and S2 B->C: C has one free seat (cap 2, S5 seated).
        # First batch takes S1 (earlier); S2 stays pooled.
        self.apply("S1", ["C-C"])
        self.apply("S2", ["C-C"])
        first = self.issue()
        self.assertEqual([m["student_id"] for m in first["group"]["members"]],
                         ["S1"])
        # Second batch cannot also grab the same C seat while S1's group
        # is pending: whatever the first group does, capacity must suffice.
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-2")
        # After the first group closes, C is full at the switch minute.
        self.respond(first["group"]["id"], "S1", "accept")
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-3")

    def test_two_groups_pending_at_once_independent_outcomes(self):
        # C has two free seats (cap 3): two one-member groups can be pending
        # at the same time, and capacity holds whether each closes or voids.
        self.service.state["swap_sessions"]["SWP1"]["classes"]["C-C"] = 3
        self.service.save()
        self.apply("S1", ["C-C"])
        first = self.issue()["group"]
        self.assertEqual([m["student_id"] for m in first["members"]], ["S1"])
        self.apply("S2", ["C-C"], request_id="app-S2")
        second = self.issue(request_id="issue-2")["group"]
        self.assertEqual([m["student_id"] for m in second["members"]], ["S2"])
        pending = self.service.swap_list_invitations({"status": "pending"})
        self.assertEqual(len(pending["invitation_groups"]), 2)
        # A third arrival into C must wait: both pending arrivals reserved.
        self.apply("S3", ["C-C"], request_id="app-S3")
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-3")
        self.assert_error("SWAP_CAPACITY_EXCEEDED", self.enroll, "S6", "C-C")
        # The first group voids (rejection): its reservation is released,
        # the second still closes, and C ends with S5+S2 at the switch.
        self.respond(first["id"], "S1", "reject")
        outcome = self.respond(second["id"], "S2", "accept")
        self.assertEqual(outcome["outcome"], "closed")
        roster = self.service.swap_session_roster("SWP1", {})
        switch_roster = {row["course_id"]: [s["student_id"] for s in row["students"]]
                         for row in roster["confirmed_switch_roster"]}
        self.assertEqual(switch_roster["C-C"], ["S2", "S5"])
        # S3's application can now take the released seat.
        third = self.issue(request_id="issue-4")["group"]
        self.assertEqual([m["student_id"] for m in third["members"]], ["S3"])

    def test_close_materializes_time_bounded_enrollments(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        group = self.issue()["group"]
        self.respond(group["id"], "S1", "accept")
        outcome = self.respond(group["id"], "S2", "accept")
        self.assertEqual(outcome["outcome"], "closed")
        enrollments = {e["key"]: e
                       for e in self.service.billing_list_enrollments()["enrollments"]}
        self.assertEqual(enrollments["S1::C-A"]["validity_periods"],
                         [{"valid_from_minute": None,
                           "valid_until_minute": 1500}])
        self.assertEqual(enrollments["S1::C-B"]["validity_periods"],
                         [{"valid_from_minute": 1500,
                           "valid_until_minute": None}])
        self.assertTrue(enrollments["S1::C-B"]["subsidy_eligible"])
        self.assertEqual(enrollments["S1::C-B"]["swap"]["group_id"], group["id"])
        # The fulfilled application cannot be rewritten by new invitations.
        self.assert_error("SWAP_APPLICATION_FULFILLED", self.apply,
                          "S1", ["C-C"], request_id="app-S1-again")

    def test_rejection_voids_group_and_restores_pool(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        self.apply("S3", ["C-B", "C-C"])
        group = self.issue()["group"]
        self.assertEqual(len(group["members"]), 3)
        outcome = self.respond(group["id"], "S2", "reject")
        self.assertEqual(outcome["outcome"], "void_rejected")
        apps = {a["student_id"]: a["status"]
                for a in self.service.swap_list_applications({})["applications"]}
        self.assertEqual(apps, {"S1": "pending", "S2": "rejected",
                                "S3": "pending"})
        # The pool kept registration order: S1 (seq) before S3.
        order = [a["student_id"] for a in self.service.swap_list_applications(
            {"status": "pending"})["applications"]]
        self.assertEqual(order, ["S1", "S3"])
        # Next batch: S2's rejected application exited, so C-B stays full —
        # S1's ring partner is gone; only S3->C-C is feasible.
        issued = self.issue(request_id="issue-2")
        members = {m["student_id"]: m["to_course_id"]
                   for m in issued["group"]["members"]}
        self.assertEqual(members, {"S3": "C-C"})

    def test_deadline_expiry_voids_group(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        group = self.issue(confirm_deadline_minute=1200)["group"]
        self.respond(group["id"], "S1", "accept")
        self.service.set_clock({"now": 1201})
        view = self.service.swap_get_invitation(group["id"])["group"]
        self.assertEqual(view["status"], "void_expired")
        apps = {a["student_id"]: a["status"]
                for a in self.service.swap_list_applications({})["applications"]}
        self.assertEqual(apps, {"S1": "pending", "S2": "pending"})
        # Responding to a voided group is rejected.
        self.assert_error("SWAP_GROUP_NOT_PENDING", self.respond,
                          group["id"], "S2", "accept")

    def test_response_rules(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        group = self.issue()["group"]
        # A non-member cannot respond.
        self.assert_error("SWAP_NOT_A_MEMBER", self.respond,
                          group["id"], "S3", "accept")
        # A parent cannot decide for another family.
        self.assert_error("SWAP_FAMILY_MISMATCH", self.respond,
                          group["id"], "S1", "accept", family_id="F2")
        self.respond(group["id"], "S1", "accept")
        self.assert_error("SWAP_RESPONSE_ALREADY_RECORDED", self.respond,
                          group["id"], "S1", "reject")

    def test_student_never_in_two_groups(self):
        self.apply("S1", ["C-C"])
        self.apply("S2", ["C-C"])
        first = self.issue()["group"]
        # S1 is invited; a second batch can only consider S2, but C's one
        # free seat is already reserved by the first group.
        self.assert_error("SWAP_NO_FEASIBLE_GROUP", self.issue,
                          request_id="issue-2")
        # S1 rejects: S1's application exits, S2 (still pooled) is selected.
        self.respond(first["id"], "S1", "reject")
        second = self.issue(request_id="issue-3")["group"]
        self.assertEqual([m["student_id"] for m in second["members"]], ["S2"])

    def test_roster_views(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        group = self.issue()["group"]
        self.respond(group["id"], "S1", "accept")
        self.respond(group["id"], "S2", "accept")
        roster = self.service.swap_session_roster("SWP1", {})

        def names(rows):
            return {row["course_id"]: [s["student_id"] for s in row["students"]]
                    for row in rows}

        self.assertEqual(names(roster["current_roster"]),
                         {"C-A": ["S1", "S3"], "C-B": ["S2", "S4"],
                          "C-C": ["S5"]})
        self.assertEqual(names(roster["confirmed_switch_roster"]),
                         {"C-A": ["S2", "S3"], "C-B": ["S1", "S4"],
                          "C-C": ["S5"]})
        self.service.set_clock({"now": 1500})
        roster = self.service.swap_session_roster("SWP1", {"at_minute": "1500"})
        self.assertEqual(names(roster["current_roster"]),
                         names(roster["confirmed_switch_roster"]))
        self.assertEqual(roster["queried_minute"], 1500)


class EnrollmentConstraintTests(SwapTestBase):
    def setUp(self):
        super().setUp()
        self.add_room("R-A")
        self.add_room("R-B")
        self.add_room("R-D", equipment="drum")
        self.add_course("C-A", "R-A")
        self.add_course("C-B", "R-B")
        self.add_course("C-D", "R-D", equipment="drum")
        for i in range(1, 5):
            self.add_family_student(f"F{i}", f"S{i}")
        self.enroll("S1", "C-A")
        self.enroll("S2", "C-A")
        self.enroll("S3", "C-B")
        self.make_session({"C-A": 2, "C-B": 2})

    def test_full_class_rejects_ordinary_enrollment(self):
        self.assert_error("SWAP_CAPACITY_EXCEEDED", self.enroll, "S4", "C-A")

    def test_free_seat_allows_ordinary_enrollment(self):
        self.enroll("S4", "C-B")
        self.assert_error("ENROLLMENT_EXISTS", self.enroll, "S4", "C-B")

    def test_one_seat_rule_across_participating_classes(self):
        self.assert_error("SWAP_ONE_SEAT_PER_STUDENT", self.enroll, "S1", "C-B")

    def test_non_participating_class_unaffected(self):
        result = self.enroll("S1", "C-D")
        self.assertEqual(result["enrollment"]["course_id"], "C-D")

    def test_constraints_lift_after_switch_minute(self):
        self.service.set_clock({"now": 1500})
        # Session is over; capacity hook no longer applies.
        result = self.enroll("S4", "C-B")
        self.assertEqual(result["enrollment"]["course_id"], "C-B")


class BillingIntegrationTests(SwapTestBase):
    def setUp(self):
        super().setUp()
        self.add_room("R-A")
        self.add_room("R-B")
        self.add_course("C-A", "R-A", price=10, eligible=True)
        self.add_course("C-B", "R-B", price=20, eligible=True)
        self.service.billing_create_period({
            "id": "P1", "start": 1000, "end": 2000, "request_id": "period-p1"})
        self.add_family_student("F1", "S1", subsidy=300)
        self.add_family_student("F2", "S2")
        self.enroll("S1", "C-A")
        self.enroll("S2", "C-B")
        self.confirm_stage("C-A", "R-A")
        self.confirm_stage("C-B", "R-B")
        self.make_session({"C-A": 1, "C-B": 1})

    def close_swap(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        group = self.issue()["group"]
        self.respond(group["id"], "S1", "accept")
        outcome = self.respond(group["id"], "S2", "accept")
        self.assertEqual(outcome["outcome"], "closed")
        return group

    def attend(self, student, course, intervals, request_id):
        return self.service.billing_upsert_attendance({
            "student_id": student, "course_id": course, "phase_index": 0,
            "intervals": intervals, "request_id": request_id})

    def assessment_row(self, family_id="F1"):
        result = self.service.billing_assessment({"family_id": family_id})
        return result["families"][0]["periods"][0]

    def test_settlement_follows_effective_enrollment(self):
        self.close_swap()
        self.service.set_clock({"now": 1600})
        # Backfilled pre-switch attendance on the OLD class still bills.
        backfill = self.attend("S1", "C-A", [{"start": 1000, "end": 1500}], "att-old")
        self.assertEqual([f["minutes"] for f in backfill["current_fragments"]],
                         [500])
        # New class bills from the switch minute at its own price.
        new_class = self.attend("S1", "C-B", [{"start": 1500, "end": 2000}], "att-new")
        fragment = new_class["current_fragments"][0]
        self.assertEqual((fragment["minutes"], fragment["unit_price_cents"]),
                         (500, 20))
        row = self.assessment_row()
        # Subsidy eligibility carries to the new class: 300 of the 15000.
        self.assertEqual((row["gross_cents"], row["subsidy_cents"],
                          row["net_cents"]), (15000, 300, 14700))

    def test_cross_switch_interval_counts_seated_portions_only(self):
        self.close_swap()
        self.service.set_clock({"now": 1600})
        old_side = self.attend("S2", "C-B", [{"start": 1400, "end": 1600}], "att-x-old")
        self.assertEqual([f["minutes"] for f in old_side["current_fragments"]],
                         [100])
        new_side = self.attend("S2", "C-A", [{"start": 1400, "end": 1600}], "att-x-new")
        self.assertEqual([f["minutes"] for f in new_side["current_fragments"]],
                         [100])

    def test_unclosed_invitation_creates_no_billing_eligibility(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        self.issue()
        self.assert_error("ENROLLMENT_MISSING", self.attend,
                          "S1", "C-B", [{"start": 1500, "end": 1600}], "att-early")

    def test_swap_back_across_two_sessions_keeps_both_windows(self):
        # Session 1: S1 A->B and S2 B->A.  Session 2 (after the first
        # switch): both swap back as a ring.
        self.close_swap()
        self.service.set_clock({"now": 1500})
        self.make_session({"C-A": 1, "C-B": 1}, switch=1800, session_id="SWP2")
        self.apply("S1", ["C-A"], request_id="app-s1-back")
        self.apply("S2", ["C-B"], request_id="app-s2-back")
        group = self.issue(session_id="SWP2", request_id="issue-back")["group"]
        self.assertEqual(sorted(m["student_id"] for m in group["members"]),
                         ["S1", "S2"])
        self.respond(group["id"], "S1", "accept", request_id="resp-back-s1")
        outcome = self.respond(group["id"], "S2", "accept", request_id="resp-back-s2")
        self.assertEqual(outcome["outcome"], "closed")
        enrollments = {e["key"]: e
                       for e in self.service.billing_list_enrollments()["enrollments"]}
        # One record per class, holding both disjoint seat windows.
        self.assertEqual(enrollments["S1::C-B"]["validity_periods"],
                         [{"valid_from_minute": 1500, "valid_until_minute": 1800}])
        self.assertEqual(enrollments["S1::C-A"]["validity_periods"],
                         [{"valid_from_minute": None, "valid_until_minute": 1500},
                          {"valid_from_minute": 1800, "valid_until_minute": None}])
        # Billing finds the right class in every window.
        self.service.set_clock({"now": 1900})
        first = self.attend("S1", "C-A",
                            [{"start": 1000, "end": 1500},
                             {"start": 1800, "end": 1900}], "att-back-a")
        self.assertEqual(sum(f["minutes"] for f in first["current_fragments"]),
                         600)
        second = self.attend("S1", "C-B", [{"start": 1500, "end": 1800}], "att-back-b")
        self.assertEqual(sum(f["minutes"] for f in second["current_fragments"]),
                         300)

    def test_per_enrollment_subsidy_flag_preserved(self):
        # S1's old enrollment opted out of subsidy; the swap keeps that.
        enrollments = self.service.state["billing_enrollments"]
        enrollments["S1::C-A"]["subsidy_eligible"] = False
        self.service.save()
        self.close_swap()
        enrollments = self.service.state["billing_enrollments"]
        self.assertFalse(enrollments["S1::C-B"]["subsidy_eligible"])
        self.service.set_clock({"now": 1600})
        self.attend("S1", "C-B", [{"start": 1500, "end": 2000}], "att-new")
        row = self.assessment_row()
        self.assertEqual((row["gross_cents"], row["subsidy_cents"]),
                         (10000, 0))

    def test_existing_bill_stays_reconcilable_across_swap(self):
        self.close_swap()
        self.service.set_clock({"now": 1600})
        self.attend("S1", "C-A", [{"start": 1000, "end": 1500}], "att-old")
        self.attend("S1", "C-B", [{"start": 1500, "end": 2000}], "att-new")
        self.service.set_clock({"now": 2001})
        bill = self.service.billing_issue_bill({
            "family_id": "F1", "period_id": "P1", "request_id": "bill-1"})["bill"]
        self.assertEqual(bill["totals"]["net_cents"], 14700)
        # Correcting pre-switch attendance after the bill keeps the old
        # enrollment as the billing basis and shows up in reconciliation.
        self.attend("S1", "C-A", [{"start": 1000, "end": 1480}], "att-old-v2")
        rec = self.service.billing_reconcile_bill(bill["id"])["reconciliation"]
        self.assertEqual((rec["delta"]["minutes"], rec["delta"]["net_cents"]),
                         (-20, -200))
        self.assertTrue(any(c["kind"] == "attendance_corrected"
                            and c["course_id"] == "C-A"
                            for c in rec["changes"]))


class PersistenceTests(SwapTestBase):
    def setUp(self):
        super().setUp()
        self.add_room("R-A")
        self.add_room("R-B")
        self.add_course("C-A", "R-A")
        self.add_course("C-B", "R-B")
        self.add_family_student("F1", "S1")
        self.add_family_student("F2", "S2")
        self.enroll("S1", "C-A")
        self.enroll("S2", "C-B")
        self.make_session({"C-A": 1, "C-B": 1})

    def restart(self):
        self.service = Service(self.state_path)

    def test_pending_group_survives_restart(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        group = self.issue()["group"]
        self.respond(group["id"], "S1", "accept")
        self.restart()
        view = self.service.swap_get_invitation(group["id"])["group"]
        self.assertEqual(view["status"], "pending")
        outcome = self.service.swap_respond_invitation(
            group["id"], {"student_id": "S2", "decision": "accept",
                          "request_id": "resp-after-restart"})
        self.assertEqual(outcome["outcome"], "closed")
        enrollments = {e["key"]: e for e in
                       self.service.billing_list_enrollments()["enrollments"]}
        self.assertEqual(enrollments["S1::C-B"]["validity_periods"],
                         [{"valid_from_minute": 1500, "valid_until_minute": None}])

    def test_idempotency_records_survive_restart(self):
        self.apply("S1", ["C-B"])
        self.apply("S2", ["C-A"])
        payload = {"request_id": "issue-1"}
        cache_key = "POST /api/swap/sessions/SWP1/invitations::request-id:issue-1"
        _status, first = self.service.idempotent_call(
            cache_key, payload,
            lambda: self.service.swap_issue_invitations("SWP1", payload))
        self.restart()
        # Re-sending the same write request returns the recorded result.
        _status, replay = self.service.idempotent_call(
            cache_key, payload,
            lambda: self.service.swap_issue_invitations("SWP1", payload))
        self.assertEqual(replay["group"]["id"], first["group"]["id"])
        self.assertEqual(len(self.service.state["swap_invitation_groups"]), 1)


class HttpSwapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "http-state.json"
        self.service = Service(self.state_path)
        self.service.set_clock({"now": 900})
        self.service.create_room({"id": "R-A", "equipment_types": ["piano"]})
        self.service.create_room({"id": "R-B", "equipment_types": ["piano"]})
        for cid, room in (("C-A", "R-A"), ("C-B", "R-B")):
            self.service.create_course({
                "id": cid, "window_start": 1000, "window_end": 2000,
                "duration_minutes": 1000, "equipment_type": "piano",
                "reachable_room_ids": [room], "max_source_level": 10,
                "phases": [{"duration_minutes": 1000, "max_external_noise": 100}]})
            self.service.billing_upsert_price({
                "course_id": cid, "unit_price_cents": 10,
                "subsidy_eligible": True, "request_id": f"price-{cid}"})
        for i in (1, 2, 3):
            self.service.billing_create_family({
                "id": f"F{i}", "subsidy_cents": 0, "request_id": f"fam-{i}"})
            self.service.billing_create_student({
                "id": f"S{i}", "family_id": f"F{i}", "request_id": f"stu-{i}"})
        self.service.billing_create_enrollment({
            "student_id": "S1", "course_id": "C-A", "request_id": "enr-s1"})
        self.service.billing_create_enrollment({
            "student_id": "S2", "course_id": "C-B", "request_id": "enr-s2"})
        self.service.swap_create_session({
            "id": "SWP1", "switch_minute": 1500,
            "classes": {"C-A": 1, "C-B": 1}, "request_id": "session"})
        self.service.swap_create_application({
            "student_id": "S1", "preferences": ["C-B"], "request_id": "app-s1"})
        self.service.swap_create_application({
            "student_id": "S2", "preferences": ["C-A"], "request_id": "app-s2"})
        self.group = self.service.swap_issue_invitations(
            "SWP1", {"request_id": "issue-1"})["group"]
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

    def test_http_routes_and_request_id_replay(self):
        status, overview = self.request("GET", "/api/swap")
        self.assertEqual(status, 200)
        self.assertEqual(overview["active_session_id"], "SWP1")
        status, sessions = self.request("GET", "/api/swap/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(len(sessions["sessions"]), 1)
        status, roster = self.request("GET", "/api/swap/sessions/SWP1/roster")
        self.assertEqual(status, 200)
        self.assertIn("confirmed_switch_roster", roster)
        status, groups = self.request("GET", "/api/swap/invitations?status=pending")
        self.assertEqual(len(groups["invitation_groups"]), 1)
        # Replay the respond write: one effect only.
        body = {"student_id": "S1", "decision": "accept",
                "request_id": "http-resp-1"}
        status, first = self.request(
            "POST", f"/api/swap/invitations/{self.group['id']}/respond", body)
        self.assertEqual(status, 200, first)
        status, replay = self.request(
            "POST", f"/api/swap/invitations/{self.group['id']}/respond", body)
        self.assertEqual(status, 200)
        self.assertEqual(replay["group"]["members"][0]["decision"], "accepted")
        changed = dict(body, decision="reject")
        status, conflict = self.request(
            "POST", f"/api/swap/invitations/{self.group['id']}/respond", changed)
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_REUSED")
        # Idempotency-Key header works as the request number too.
        status, second = self.request(
            "POST", f"/api/swap/invitations/{self.group['id']}/respond",
            {"student_id": "S2", "decision": "accept"},
            headers={"Idempotency-Key": "hdr-resp-s2"})
        self.assertEqual(status, 200, second)
        self.assertEqual(second["outcome"], "closed")
        status, events = self.request("GET", "/api/swap/events")
        self.assertEqual(status, 200)
        self.assertTrue(any(e["kind"] == "swap_group_closed"
                            for e in events["events"]))

    def test_http_concurrent_responses_close_group_once(self):
        barrier = threading.Barrier(2)
        results = []

        def respond(student):
            barrier.wait()
            status, payload = self.request(
                "POST", f"/api/swap/invitations/{self.group['id']}/respond",
                {"student_id": student, "decision": "accept",
                 "request_id": f"race-{student}"})
            results.append((student, status, payload.get("outcome")))

        threads = [threading.Thread(target=respond, args=(s,))
                   for s in ("S1", "S2")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(r[1] for r in results), [200, 200])
        self.assertEqual(sorted(r[2] for r in results), ["closed", "pending"])
        group = self.service.swap_get_invitation(self.group["id"])["group"]
        self.assertEqual(group["status"], "closed")
        self.assertEqual(len(self.service.state["swap_invitation_groups"]), 1)

    def test_http_concurrent_issue_and_enrollment_keep_capacity(self):
        # Clear the setUp's pending group so S1/S2 return to a clean pool.
        self.service.swap_respond_invitation(
            self.group["id"], {"student_id": "S1", "decision": "reject",
                               "request_id": "setup-void"})
        s2_app = self.service.swap_list_applications(
            {"student_id": "S2", "status": "pending"})["applications"][0]
        self.service.swap_withdraw_application(
            s2_app["id"], {"request_id": "setup-withdraw"})
        # C-C joins the session with two seats; S3 takes one of them.
        self.service.create_room({"id": "R-C", "equipment_types": ["flute"]})
        self.service.create_course({
            "id": "C-C", "window_start": 1000, "window_end": 2000,
            "duration_minutes": 1000, "equipment_type": "flute",
            "reachable_room_ids": ["R-C"], "max_source_level": 10,
            "phases": [{"duration_minutes": 1000, "max_external_noise": 100}]})
        self.service.state["swap_sessions"]["SWP1"]["classes"]["C-C"] = 2
        self.service.save()
        self.service.billing_create_enrollment({
            "student_id": "S3", "course_id": "C-C", "request_id": "enr-s3-c"})
        self.service.billing_create_family({
            "id": "F5", "subsidy_cents": 0, "request_id": "fam-5"})
        self.service.billing_create_student({
            "id": "S5", "family_id": "F5", "request_id": "stu-5"})
        self.service.swap_create_application({
            "student_id": "S1", "preferences": ["C-C"], "request_id": "app-s1-c"})
        self.service.swap_create_application({
            "student_id": "S2", "preferences": ["C-C"], "request_id": "app-s2-c"})
        # One free C-C seat; an invitation batch and two identical ordinary
        # enrollments race for it.
        barrier = threading.Barrier(3)
        outcomes = []

        def issue():
            barrier.wait()
            status, payload = self.request(
                "POST", "/api/swap/sessions/SWP1/invitations",
                {"request_id": "race-issue"})
            outcomes.append(("issue", status,
                             (payload.get("error") or {}).get("code")))

        def enroll(tag):
            barrier.wait()
            status, payload = self.request(
                "POST", "/api/billing/enrollments",
                {"student_id": "S5", "course_id": "C-C",
                 "request_id": f"race-enroll-{tag}"})
            outcomes.append((f"enroll-{tag}", status,
                             (payload.get("error") or {}).get("code")))

        threads = [threading.Thread(target=issue),
                   threading.Thread(target=enroll, args=("a",)),
                   threading.Thread(target=enroll, args=("b",))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # The single free seat goes to exactly one claimant; every loser is
        # a clean conflict, never an over-booking.
        successes = [o for o in outcomes if o[1] == 200]
        failures = [o for o in outcomes if o[1] == 409]
        self.assertEqual(len(successes), 1, outcomes)
        self.assertEqual(len(failures), 2, outcomes)
        allowed = {"SWAP_CAPACITY_EXCEEDED", "SWAP_NO_FEASIBLE_GROUP",
                   "ENROLLMENT_EXISTS"}
        self.assertTrue(all(f[2] in allowed for f in failures), outcomes)
        reserved = self.service._swap_future_reserved_locked(
            self.service.state["swap_sessions"]["SWP1"], "C-C")
        self.assertLessEqual(reserved, 2)


class ExampleScriptTests(unittest.TestCase):
    def test_rerunnable_demo_script_passes(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "examples" / "swap_demo.py")],
            cwd=str(ROOT), capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0,
                         f"demo failed:\nSTDOUT:\n{proc.stdout[-4000:]}\n"
                         f"STDERR:\n{proc.stderr[-4000:]}")
        self.assertIn("SWAP DEMO OK", proc.stdout)
        self.assertIn("one rejection voids the whole group", proc.stdout)
        self.assertIn("confirmed post-switch roster", proc.stdout)
        self.assertIn("backfilled pre-switch attendance", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
