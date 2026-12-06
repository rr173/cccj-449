#!/usr/bin/env python3
"""Rerunnable end-to-end mid-term class-swap demo for the youth center.

This script starts the *real* stdlib HTTP service in-process (ephemeral port,
fresh JSON state), drives every step over HTTP exactly like the registrar,
parents and teachers would, restarts the service against the same state file
to prove persistence, and checks the headline story:

  1. Two piano classes C-A and C-B are both FULL (2 of 2 seats); flute class
     C-FLUTE has one free seat.  Ordinary enrollment into a full
     participating class is rejected.
  2. Parents file swap applications; one batch of invitations swaps S1 and
     S2 between the full classes as a RING and routes S3 to the flute class
     (its second preference, because C-B has no reservable seat).
  3. S3's parent rejects: the whole group is void, S1/S2 applications return
     to the pool keeping their registration order, S3's application exits.
     A pending/voided invitation creates no new-class billing eligibility.
  4. A second batch closes the ring swap; S3 re-applies and closes into the
     flute class.  The registrar reads the current roster, the confirmed
     post-switch roster, and every group's destinations and decisions.
  5. At the switch minute the teacher's name list changes over; afterwards
     the teacher BACKFILLS pre-switch attendance on the old class and it
     still finds the old enrollment; presence intervals crossing the switch
     minute only count the seated portions; the new class bills with its own
     unit price while the family's subsidy eligibility carries over.
  6. The family's original bill is issued and collected; a later correction
     of pre-switch attendance reopens a refundable balance that is settled
     by an original-route refund — existing bills and payments stay
     reconcilable.

Run:
    python3 examples/swap_demo.py
    python3 examples/swap_demo.py --state /tmp/swap-demo-state.json

Only the Python standard library is used.  Exit code is 0 when every check
passes.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from music_scheduler.http_server import create_server  # noqa: E402


def yuan(fen: int) -> str:
    sign = "-" if fen < 0 else ""
    return f"{sign}{abs(int(fen)) / 100:.2f} 元"


class HttpClient:
    def __init__(self, port: int):
        self.port = port

    def call(self, method: str, path: str, body: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json; charset=utf-8"}
        if headers:
            hdrs.update(headers)
        conn.request(method, path, body=data, headers=hdrs)
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            payload = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            payload = {"_raw": raw.decode("utf-8", errors="replace")}
        return response.status, payload


class Demo:
    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.server = None
        self.thread = None
        self.http: HttpClient | None = None
        self.failures: list[str] = []
        self.checks = 0

    # -- server lifecycle --------------------------------------------------
    def start(self) -> None:
        self.server = create_server("127.0.0.1", 0, self.state_path)
        self.server.RequestHandlerClass.log_message = lambda *args, **kwargs: None
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.http = HttpClient(self.server.server_address[1])
        print(f"[server] http://127.0.0.1:{self.server.server_address[1]} "
              f"state={self.state_path}")

    def restart(self) -> None:
        print("\n[restart] stopping HTTP service and reopening the same state file ...")
        assert self.server is not None and self.thread is not None
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.start()

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)

    # -- assertion helpers --------------------------------------------------
    def check(self, condition: bool, label: str, detail: str = "") -> None:
        self.checks += 1
        mark = "PASS" if condition else "FAIL"
        print(f"  [{mark}] {label}" + (f"  -- {detail}" if detail and not condition else ""))
        if not condition:
            self.failures.append(f"{label} {detail}")

    def call(self, method: str, path: str, body: dict[str, Any] | None = None,
             headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        assert self.http is not None
        return self.http.call(method, path, body, headers)

    def post(self, path: str, body: dict[str, Any], expected: int = 200) -> dict[str, Any]:
        status, payload = self.call("POST", path, body)
        if status != expected:
            raise AssertionError(
                f"POST {path} with request_id={body.get('request_id')} returned "
                f"{status} (expected {expected}): "
                + json.dumps(payload, ensure_ascii=False)[:1200])
        return payload

    def get(self, path: str, expected: int = 200) -> dict[str, Any]:
        status, payload = self.call("GET", path)
        if status != expected:
            raise AssertionError(f"GET {path} returned {status}: "
                                 + json.dumps(payload, ensure_ascii=False)[:1200])
        return payload

    def expect_error(self, method: str, path: str, body: dict[str, Any] | None,
                     code: str) -> dict[str, Any]:
        status, payload = self.call(method, path, body)
        actual = (payload.get("error") or {}).get("code")
        self.check(status in (400, 404, 409), f"rejected with {code}",
                   f"status={status} code={actual}")
        self.check(actual == code, f"error code is {code}", f"got {actual}: {payload}")
        return payload

    def run(self) -> int:
        try:
            self._run()
        finally:
            self.stop()
        print("\n" + "=" * 78)
        print(f"checks: {self.checks} passed, {len(self.failures)} failed")
        if self.failures:
            for failure in self.failures:
                print(f"  FAIL: {failure}")
            return 1
        print("SWAP DEMO OK — 满班成环互换、整组确认与切换后补报原班出勤故事成立。")
        return 0

    # -- small scenario helpers --------------------------------------------
    def roster_map(self, rows: list[dict[str, Any]]) -> dict[str, list[str]]:
        return {row["course_id"]: [s["student_id"] for s in row["students"]]
                for row in rows}

    # -- the scenario ------------------------------------------------------
    def _run(self) -> None:
        print("== 0. 健康检查与接口目录 ==")
        health = self.get("/health")
        self.check(health["ok"] is True, "GET /health ok")
        catalog = self.get("/api")
        self.check(any("swap/sessions" in e for e in catalog["endpoints"]),
                   "API catalog lists swap endpoints")

        print("\n== 1. 学期设置：时钟、房间、课程、单价、账期、家庭与报名 ==")
        self.post("/api/clock", {"now": 900, "request_id": "demo-clock-1"})
        for room_id, equipment in (("R-A", "piano"), ("R-B", "piano"),
                                   ("R-C", "flute"), ("R-D", "drum")):
            self.post("/api/rooms", {"id": room_id, "name": room_id,
                                     "equipment_types": [equipment],
                                     "request_id": f"room-{room_id}"})
        courses = {
            "C-A": ("钢琴A班", "R-A", "piano", 10, True),
            "C-B": ("钢琴B班", "R-B", "piano", 20, True),
            "C-FLUTE": ("长笛班", "R-C", "flute", 5, True),
            "C-DRUM": ("架子鼓班", "R-D", "drum", 1, False),
        }
        for cid, (name, room, equipment, price, eligible) in courses.items():
            self.post("/api/courses", {
                "id": cid, "name": name, "window_start": 1000, "window_end": 2000,
                "equipment_type": equipment, "reachable_room_ids": [room],
                "max_source_level": 10, "auto_plan": False,
                "phases": [{"name": "练习", "duration_minutes": 1000,
                            "max_external_noise": 100}],
                "request_id": f"course-{cid}"})
            self.post("/api/billing/price-book", {
                "course_id": cid, "unit_price_cents": price,
                "subsidy_eligible": eligible, "request_id": f"price-{cid}"})
        self.post("/api/billing/periods", {
            "id": "P1", "name": "学期账期", "start": 1000, "end": 2000,
            "request_id": "period-p1"})
        subsidies = {"F1": 300}
        for index in range(1, 7):
            fid, sid = f"F{index}", f"S{index}"
            self.post("/api/billing/families", {
                "id": fid, "name": f"家庭{index}",
                "subsidy_cents": subsidies.get(fid, 0), "request_id": f"family-{fid}"})
            self.post("/api/billing/students", {
                "id": sid, "name": f"学员{index}", "family_id": fid,
                "request_id": f"student-{sid}"})
        for sid, cid in (("S1", "C-A"), ("S2", "C-B"), ("S3", "C-A"),
                         ("S4", "C-B"), ("S5", "C-FLUTE")):
            self.post("/api/billing/enrollments", {
                "student_id": sid, "course_id": cid, "request_id": f"enroll-{sid}"})
        # 值班员确认三个参与班的实际练习阶段 [1000, 2000)。
        for cid, room in (("C-A", "R-A"), ("C-B", "R-B"), ("C-FLUTE", "R-C")):
            self.post(f"/api/courses/{cid}/confirm-start", {
                "room_id": room, "at_minute": 1000, "station_id": "duty",
                "request_id": f"start-{cid}"})
            self.post(f"/api/courses/{cid}/confirm-end", {
                "phase_index": 0, "ended_at": 2000, "station_id": "duty",
                "request_id": f"end-{cid}"})
        print("  C-A/C-B 各 2 人满班，C-FLUTE 1/2，切换分钟 1500，账期 [1000,2000)")

        print("\n== 2. 教务登记换班活动：参与班名额上限 + 统一切换分钟 ==")
        session = self.post("/api/swap/sessions", {
            "id": "SWP-2026-1", "switch_minute": 1500,
            "classes": [{"course_id": "C-A", "capacity": 2},
                        {"course_id": "C-B", "capacity": 2},
                        {"course_id": "C-FLUTE", "capacity": 2}],
            "request_id": "swap-session-1"})["session"]
        self.check(session["status"] == "open", "session is open")
        counts = {c["course_id"]: (c["current_count"], c["capacity"])
                  for c in session["classes"]}
        self.check(counts == {"C-A": (2, 2), "C-B": (2, 2), "C-FLUTE": (1, 2)},
                   "session starts from the current enrollment list",
                   f"counts={counts}")
        # 满班普通报名被拒；非参与班不受影响。
        self.expect_error("POST", "/api/billing/enrollments", {
            "student_id": "S6", "course_id": "C-A",
            "request_id": "enroll-s6-a"}, "SWAP_CAPACITY_EXCEEDED")
        # 同一学员在参与班里只能占一个班位。
        self.expect_error("POST", "/api/billing/enrollments", {
            "student_id": "S1", "course_id": "C-FLUTE",
            "request_id": "enroll-s1-flute"}, "SWAP_ONE_SEAT_PER_STUDENT")

        print("\n== 3. 家长登记换班申请（按偏好排列目标班）==")
        app1 = self.post("/api/swap/applications", {
            "student_id": "S1", "preferences": ["C-B"],
            "request_id": "swap-app-s1"})["application"]
        self.check(app1["from_course_id"] == "C-A" and app1["status"] == "pending",
                   "S1 application registered from C-A")
        app2 = self.post("/api/swap/applications", {
            "student_id": "S2", "preferences": ["C-A"],
            "request_id": "swap-app-s2"})["application"]
        app3 = self.post("/api/swap/applications", {
            "student_id": "S3", "preferences": ["C-B", "C-FLUTE"],
            "request_id": "swap-app-s3"})["application"]
        self.check(app3["preferences"] == ["C-B", "C-FLUTE"],
                   "S3 keeps an ordered preference list")
        self.expect_error("POST", "/api/swap/applications", {
            "student_id": "S1", "preferences": ["C-B"],
            "request_id": "swap-app-s1-dup"}, "SWAP_APPLICATION_PENDING")
        self.expect_error("POST", "/api/swap/applications", {
            "student_id": "S6", "preferences": ["C-A"],
            "request_id": "swap-app-s6"}, "SWAP_NOT_ENROLLED")

        print("\n== 4. 第一组邀约：满班成环互换 + 按志愿顺序分配 ==")
        self.expect_error("POST", "/api/swap/sessions/SWP-2026-1/invitations", {
            "confirm_deadline_minute": 1501,
            "request_id": "swap-issue-bad"}, "SWAP_DEADLINE_INVALID")
        issued1 = self.post("/api/swap/sessions/SWP-2026-1/invitations", {
            "confirm_deadline_minute": 1490, "request_id": "swap-issue-1"})
        group1 = issued1["group"]
        members1 = {m["student_id"]: (m["from_course_id"], m["to_course_id"],
                                      m["preference_rank"])
                    for m in group1["members"]}
        self.check(members1 == {"S1": ("C-A", "C-B", 0),
                                "S2": ("C-B", "C-A", 0),
                                "S3": ("C-A", "C-FLUTE", 1)},
                   "ring swap S1<->S2 plus S3->C-FLUTE (2nd preference)",
                   f"members={members1}")
        self.check(group1["confirm_deadline_minute"] == 1490
                   and group1["switch_minute"] == 1500,
                   "group members/destinations/deadline fixed at publish")
        # 全部申请都被占用后，没有可再邀请的申请。
        self.expect_error("POST", "/api/swap/sessions/SWP-2026-1/invitations", {
            "request_id": "swap-issue-empty"}, "SWAP_NO_FEASIBLE_GROUP")
        # 未成交的邀约不产生新班计费资格。
        self.expect_error("POST", "/api/billing/attendance", {
            "student_id": "S3", "course_id": "C-FLUTE", "phase_index": 0,
            "intervals": [{"start": 1500, "end": 1600}],
            "request_id": "att-s3-early"}, "ENROLLMENT_MISSING")

        print("\n== 5. S1 家长同意；重启服务；S3 家长拒绝 -> 整组作废 ==")
        resp1 = self.post(f"/api/swap/invitations/{group1['id']}/respond", {
            "student_id": "S1", "decision": "accept", "family_id": "F1",
            "request_id": "swap-resp-g1-s1"})
        self.check(resp1["outcome"] == "pending", "S1 accepted, group still pending")
        self.restart()
        pending = self.get(f"/api/swap/invitations/{group1['id']}")["group"]
        decisions = {m["student_id"]: m["decision"] for m in pending["members"]}
        self.check(pending["status"] == "pending"
                   and decisions == {"S1": "accepted", "S2": "pending", "S3": "pending"},
                   "pending group survives a restart with S1's acceptance",
                   f"status={pending['status']} decisions={decisions}")
        resp3 = self.post(f"/api/swap/invitations/{group1['id']}/respond", {
            "student_id": "S3", "decision": "reject",
            "request_id": "swap-resp-g1-s3"})
        self.check(resp3["outcome"] == "void_rejected",
                   "one rejection voids the whole group")
        apps = {a["student_id"]: a["status"]
                for a in self.get("/api/swap/applications")["applications"]}
        self.check(apps == {"S1": "pending", "S2": "pending", "S3": "rejected"},
                   "rejecter's application exits; others return to the pool",
                   f"applications={apps}")
        order = [a["student_id"] for a in
                 self.get("/api/swap/applications?status=pending")["applications"]]
        self.check(order == ["S1", "S2"],
                   "returned applications keep their registration order",
                   f"order={order}")

        print("\n== 6. 第二组邀约成交：原班班位持有至切换分钟 ==")
        issued2 = self.post("/api/swap/sessions/SWP-2026-1/invitations", {
            "request_id": "swap-issue-2"})
        group2 = issued2["group"]
        members2 = {m["student_id"]: (m["from_course_id"], m["to_course_id"])
                    for m in group2["members"]}
        self.check(members2 == {"S1": ("C-A", "C-B"), "S2": ("C-B", "C-A")},
                   "second batch re-selects the ring from the pool",
                   f"members={members2}")
        self.check(group2["confirm_deadline_minute"] == 1500,
                   "confirmation deadline defaults to the switch minute")
        self.post(f"/api/swap/invitations/{group2['id']}/respond", {
            "student_id": "S2", "decision": "accept", "request_id": "swap-resp-g2-s2"})
        closed2 = self.post(f"/api/swap/invitations/{group2['id']}/respond", {
            "student_id": "S1", "decision": "accept", "request_id": "swap-resp-g2-s1"})
        self.check(closed2["outcome"] == "closed",
                   "all members agreed before the deadline: group closed")
        roster = self.get("/api/swap/sessions/SWP-2026-1/roster")
        self.check(self.roster_map(roster["current_roster"]) == {
            "C-A": ["S1", "S3"], "C-B": ["S2", "S4"], "C-FLUTE": ["S5"]},
            "current roster unchanged before the switch minute",
            f"current={self.roster_map(roster['current_roster'])}")
        self.check(self.roster_map(roster["confirmed_switch_roster"]) == {
            "C-A": ["S2", "S3"], "C-B": ["S1", "S4"], "C-FLUTE": ["S5"]},
            "confirmed post-switch roster shows the ring swap",
            f"switch={self.roster_map(roster['confirmed_switch_roster'])}")

        print("\n== 7. S3 重新申请并成交进长笛班；名额与班位约束 ==")
        app3b = self.post("/api/swap/applications", {
            "student_id": "S3", "preferences": ["C-FLUTE"],
            "request_id": "swap-app-s3-v2"})["application"]
        self.check(app3b["status"] == "pending",
                   "S3 may re-apply after the rejected application exited")
        issued3 = self.post("/api/swap/sessions/SWP-2026-1/invitations", {
            "request_id": "swap-issue-3"})
        group3 = issued3["group"]
        self.check([(m["student_id"], m["to_course_id"]) for m in group3["members"]]
                   == [("S3", "C-FLUTE")], "third batch moves S3 to C-FLUTE")
        closed3 = self.post(f"/api/swap/invitations/{group3['id']}/respond", {
            "student_id": "S3", "decision": "accept", "request_id": "swap-resp-g3-s3"})
        self.check(closed3["outcome"] == "closed", "S3's group closed")
        # 已成交学员的申请办结，不能再被新邀约改写。
        self.expect_error("POST", "/api/swap/applications", {
            "student_id": "S1", "preferences": ["C-FLUTE"],
            "request_id": "swap-app-s1-again"}, "SWAP_APPLICATION_FULFILLED")
        # 普通报名：C-FLUTE 切换后满员（S5+S3），C-A 当前仍满（S1/S3 持有至切换）。
        self.expect_error("POST", "/api/billing/enrollments", {
            "student_id": "S6", "course_id": "C-FLUTE",
            "request_id": "enroll-s6-flute"}, "SWAP_CAPACITY_EXCEEDED")
        self.expect_error("POST", "/api/billing/enrollments", {
            "student_id": "S6", "course_id": "C-A",
            "request_id": "enroll-s6-a2"}, "SWAP_CAPACITY_EXCEEDED")
        ok_enroll = self.post("/api/billing/enrollments", {
            "student_id": "S6", "course_id": "C-DRUM",
            "request_id": "enroll-s6-drum"})
        self.check(ok_enroll["ok"] is True,
                   "ordinary enrollment into a non-participating class still works")

        print("\n== 8. 写请求幂等：重送不重复生效，同号换体被拒 ==")
        replay3 = self.post("/api/swap/sessions/SWP-2026-1/invitations", {
            "request_id": "swap-issue-3"})
        self.check(replay3["group"]["id"] == group3["id"],
                   "replayed issue request returns the same group")
        groups_now = self.get("/api/swap/invitations")["invitation_groups"]
        self.check(len(groups_now) == 3, "no duplicate group was created",
                   f"groups={len(groups_now)}")
        replay_resp = self.post(f"/api/swap/invitations/{group3['id']}/respond", {
            "student_id": "S3", "decision": "accept", "request_id": "swap-resp-g3-s3"})
        self.check(replay_resp["outcome"] == "closed",
                   "replayed response returns the first result")
        self.expect_error("POST", f"/api/swap/invitations/{group3['id']}/respond", {
            "student_id": "S3", "decision": "reject",
            "request_id": "swap-resp-g3-s3"}, "IDEMPOTENCY_KEY_REUSED")

        print("\n== 9. 切换分钟到来：老师拿到新的点名名单 ==")
        self.post("/api/clock", {"now": 1500, "request_id": "demo-clock-2"})
        roster1500 = self.get("/api/swap/sessions/SWP-2026-1/roster")
        current1500 = self.roster_map(roster1500["current_roster"])
        self.check(current1500 == {"C-A": ["S2"], "C-B": ["S1", "S4"],
                                   "C-FLUTE": ["S3", "S5"]},
                   "at the switch minute all members are in their new classes",
                   f"current={current1500}")
        self.check(current1500 == self.roster_map(roster1500["confirmed_switch_roster"]),
                   "current roster now equals the confirmed post-switch roster")
        session_view = self.get("/api/swap/sessions/SWP-2026-1")["session"]
        self.check(session_view["status"] == "switched",
                   "session reports switched after the switch minute")

        print("\n== 10. 切换后补报原班出勤；跨切换区间只计有班位部分 ==")
        att_s1a = self.post("/api/billing/attendance", {
            "student_id": "S1", "course_id": "C-A", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 1500}],
            "request_id": "att-s1-old"}, )
        minutes = [f["minutes"] for f in att_s1a["current_fragments"]]
        self.check(minutes == [500],
                   "backfilled pre-switch attendance bills 500 min on the old class",
                   f"minutes={minutes}")
        price = {f["unit_price_cents"] for f in att_s1a["current_fragments"]}
        self.check(price == {10}, "old class keeps its own unit price")
        att_s1b = self.post("/api/billing/attendance", {
            "student_id": "S1", "course_id": "C-B", "phase_index": 0,
            "intervals": [{"start": 1500, "end": 2000}],
            "request_id": "att-s1-new"})
        frag_b = att_s1b["current_fragments"]
        self.check([f["minutes"] for f in frag_b] == [500]
                   and {f["unit_price_cents"] for f in frag_b} == {20},
                   "new class bills from the switch minute at its own price")
        # 跨切换分钟的在场区间只计各自有班位的部分。
        att_s2b = self.post("/api/billing/attendance", {
            "student_id": "S2", "course_id": "C-B", "phase_index": 0,
            "intervals": [{"start": 1400, "end": 1600}],
            "request_id": "att-s2-old"})
        self.check([f["minutes"] for f in att_s2b["current_fragments"]] == [100],
                   "cross-switch interval on the old class counts [1400,1500) only")
        att_s2a = self.post("/api/billing/attendance", {
            "student_id": "S2", "course_id": "C-A", "phase_index": 0,
            "intervals": [{"start": 1400, "end": 1600}],
            "request_id": "att-s2-new"})
        self.check([f["minutes"] for f in att_s2a["current_fragments"]] == [100],
                   "cross-switch interval on the new class counts [1500,1600) only")
        self.post("/api/billing/attendance", {
            "student_id": "S3", "course_id": "C-A", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 1500}], "request_id": "att-s3-old"})
        self.post("/api/billing/attendance", {
            "student_id": "S3", "course_id": "C-FLUTE", "phase_index": 0,
            "intervals": [{"start": 1500, "end": 2000}], "request_id": "att-s3-new"})
        self.post("/api/billing/attendance", {
            "student_id": "S4", "course_id": "C-B", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 2000}], "request_id": "att-s4"})
        self.post("/api/billing/attendance", {
            "student_id": "S5", "course_id": "C-FLUTE", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 2000}], "request_id": "att-s5"})

        print("\n== 11. 结算：换班保留补助资格，新班采用新班单价 ==")
        assess = self.get("/api/billing/assessment?family_id=F1")
        row1 = assess["families"][0]["periods"][0]
        self.check((row1["minutes"], row1["gross_cents"], row1["subsidy_cents"],
                    row1["net_cents"]) == (1000, 15000, 300, 14700),
                   "F1 assessed 1000 min, gross 150.00 元, subsidy 3.00 元, "
                   f"net {yuan(14700)}",
                   f"row={row1['minutes']}/{row1['gross_cents']}/"
                   f"{row1['subsidy_cents']}/{row1['net_cents']}")
        row2 = self.get("/api/billing/assessment?family_id=F2")["families"][0]["periods"][0]
        self.check((row2["gross_cents"], row2["net_cents"]) == (3000, 3000),
                   "F2 assessed 30.00 元 across old/new classes")
        self.post("/api/clock", {"now": 2001, "request_id": "demo-clock-3"})
        bill = self.post("/api/billing/bills/issue", {
            "family_id": "F1", "period_id": "P1", "request_id": "bill-f1-p1"})["bill"]
        self.check(bill["totals"] == {"minutes": 1000, "fragment_count": 2,
                                      "gross_cents": 15000, "subsidy_cents": 300,
                                      "net_cents": 14700},
                   "original bill snapshots the swap-adjusted fragments",
                   f"totals={bill['totals']}")
        receipt = self.post("/api/billing/receipts", {
            "family_id": "F1", "period_id": "P1", "amount_cents": 14700,
            "id": "RCP-F1-P1", "request_id": "receipt-f1-p1"})
        self.check(receipt["ledger"]["state"] == "settled",
                   "family collects the full bill")

        print("\n== 12. 更正切换前出勤 -> 对账差额 -> 原路退款结清 ==")
        corrected = self.post("/api/billing/attendance", {
            "student_id": "S1", "course_id": "C-A", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 1480}],
            "request_id": "att-s1-old-v2"})
        self.check(corrected["revision"] == 2, "correction bumps the group revision")
        reconciliation = self.get(
            f"/api/billing/bills/{bill['id']}/reconciliation")["reconciliation"]
        delta = reconciliation["delta"]
        self.check((delta["minutes"], delta["gross_cents"], delta["net_cents"])
                   == (-20, -200, -200),
                   "pre-switch correction still finds the old-class enrollment",
                   f"delta={delta}")
        self.check(any(c["kind"] == "attendance_corrected"
                       and c["course_id"] == "C-A"
                       for c in reconciliation["changes"]),
                   "reconciliation lists the corrected old-class attendance")
        self.check(reconciliation["balance_cents"] == -200,
                   f"balance reopens as refundable {yuan(-200)}")
        refund = self.post("/api/billing/refunds", {
            "family_id": "F1", "period_id": "P1", "amount_cents": 200,
            "source_payment_id": "RCP-F1-P1", "request_id": "refund-f1-p1"})
        self.check(refund["ledger"]["state"] == "settled",
                   "original-route refund settles the correction")

        print("\n== 13. 教务台账：各组去向与确认结果可复查 ==")
        groups = self.get("/api/swap/invitations?session_id=SWP-2026-1")["invitation_groups"]
        outcomes = {g["id"]: g["status"] for g in groups}
        self.check(sorted(outcomes.values()) == ["closed", "closed", "void_rejected"],
                   "all three groups' outcomes are queryable",
                   f"outcomes={outcomes}")
        events = self.get("/api/swap/events")["events"]
        self.check(any(e["kind"] == "swap_group_closed" for e in events)
                   and any(e["kind"] == "swap_group_voided" for e in events),
                   "swap audit events recorded")
        billing_events = self.get("/api/billing/events?kind=enrollment_switched")["events"]
        self.check(len(billing_events) == 3,
                   "billing audit shows the three switched enrollments",
                   f"events={len(billing_events)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Mid-term class-swap HTTP demo")
    parser.add_argument("--state", type=Path, default=None,
                        help="JSON state path (default: a fresh temp directory)")
    args = parser.parse_args()

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.state is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="swap-demo-")
        state_path = Path(temp_dir.name) / "swap-state.json"
    else:
        state_path = args.state
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if state_path.exists():
            state_path.unlink()  # the demo is a reproducible walkthrough

    demo = Demo(state_path)
    demo.start()
    try:
        return demo.run()
    finally:
        demo.stop()
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
