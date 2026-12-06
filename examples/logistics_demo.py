#!/usr/bin/env python3
"""Rerunnable end-to-end demo: movable digital pianos and delivery orders.

This script starts the *real* stdlib HTTP service in-process (ephemeral port,
fresh JSON state) and drives the whole story over HTTP like the equipment
clerk and the duty officer would:

  1. The centre buys movable digital pianos.  Practice phases declare a
     mobile-equipment need; rooms' fixed equipment lists cannot substitute
     (a plan generated before any unit exists is infeasible).
  2. The joint solver assigns the physical unit per phase and chains
     delivery orders along registered directed transport routes.  The pure
     acoustic layout (both piano classes at minute 1000 in different rooms)
     is adjusted: with a single unit and 8 transport minutes the second
     class moves to 1048.
  3. On-site facts: the duty officer confirms stage end, the porter confirms
     departure in the same minute, a REPLAN keeps the dispatched delivery
     signable under its original id and destination, sign-off happens after
     the replan, and the unit is then used to start the next class.
  4. Overdue equipment (expected practice end passed without confirmation)
     is excluded from new plans until the end is confirmed; un-dispatched
     instructions of replaced plans go stale and cannot be dispatched.
  5. A two-phase course shows the transition-gap workflow: confirm the
     previous stage actually ended, run the delivery in the gap, then
     confirm the next stage's arrival with the plan-assigned unit.
  6. Request-id idempotency survives a service restart.

Run:
    python3 examples/logistics_demo.py
    python3 examples/logistics_demo.py --state /tmp/logistics-demo-state.json

Only the Python standard library is used.  Exit code 0 means every check
passed.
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
        print("\n[restart] 停止 HTTP 服务并用同一状态文件重新打开 ...")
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

    def expect_error(self, method: str, path: str, body: dict[str, Any],
                     code: str) -> dict[str, Any]:
        status, payload = self.call(method, path, body)
        actual = (payload.get("error") or {}).get("code")
        self.check(status in (400, 404, 409),
                   f"rejected {body.get('request_id')} with {code}",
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
        print("LOGISTICS DEMO OK — 移动电钢琴配送与开课确认故事成立。")
        return 0

    # -- the scenario ------------------------------------------------------
    def _run(self) -> None:
        print("== 0. 健康检查与接口目录 ==")
        health = self.get("/health")
        self.check(health["ok"] is True, "GET /health ok")
        catalog = self.get("/api")
        self.check(any("deliveries" in e for e in catalog["endpoints"]),
                   "API catalog lists delivery endpoints")
        self.check(any("transport-routes" in e for e in catalog["endpoints"]),
                   "API catalog lists transport route endpoints")

        print("\n== 1. 场地：三间普通教室、声学链路、有向搬运路线 ==")
        self.post("/api/clock", {"now": 990, "request_id": "lg-clock-0"})
        for room_id, name in (("R-101", "101 教室"), ("R-102", "102 教室"),
                              ("R-103", "103 教室")):
            self.post("/api/rooms", {"id": room_id, "name": name,
                                     "equipment_types": [],
                                     "request_id": f"lg-room-{room_id}"})
        # Acoustic links: tiny directed coefficients, so parallel classes in
        # different rooms are acoustically fine.
        self.post("/api/room-pairs", {
            "room_a_id": "R-101", "room_b_id": "R-102", "door_id": "D-101-102",
            "travel_minutes": 2,
            "directed": [
                {"source_room_id": "R-101", "target_room_id": "R-102",
                 "closed_transfer": "1/100", "open_transfer": "1/10"},
                {"source_room_id": "R-102", "target_room_id": "R-101",
                 "closed_transfer": "1/100", "open_transfer": "1/10"},
            ], "request_id": "lg-pair-101-102"})
        self.post("/api/room-pairs", {
            "room_a_id": "R-102", "room_b_id": "R-103", "door_id": "D-102-103",
            "travel_minutes": 2,
            "directed": [
                {"source_room_id": "R-102", "target_room_id": "R-103",
                 "closed_transfer": "1/100", "open_transfer": "1/10"},
                {"source_room_id": "R-103", "target_room_id": "R-102",
                 "closed_transfer": "1/100", "open_transfer": "1/10"},
            ], "request_id": "lg-pair-102-103"})
        # Directed transport routes for the equipment trolleys.
        for a, b, minutes in (("R-101", "R-102", 8), ("R-102", "R-101", 8),
                              ("R-102", "R-103", 6), ("R-103", "R-102", 6),
                              ("R-101", "R-103", 12), ("R-103", "R-101", 12)):
            route = self.post("/api/transport-routes", {
                "from_room_id": a, "to_room_id": b, "minutes": minutes,
                "request_id": f"lg-route-{a}-{b}"})["route"]
            self.check(route["minutes"] == minutes and route["from_room_id"] == a,
                       f"登记有向搬运路线 {a} -> {b} = {minutes} 分钟")
        routes = self.get("/api/transport-routes")["transport_routes"]
        self.check(len(routes) == 6, "六条有向搬运路线已登记")

        print("\n== 2. 课程：两个单阶段电钢琴班（阶段注明移动器材）+ 一个无声乐器材需求的声乐班 ==")
        for course_id, name, room, w_end, duration in (
                ("C-PIANO-A", "电钢琴初级班", "R-101", 1040, 40),
                ("C-PIANO-B", "电钢琴提高班", "R-102", 1200, 40)):
            self.post("/api/courses", {
                "id": course_id, "name": name,
                "window_start": 1000, "window_end": w_end,
                "reachable_room_ids": [room], "max_source_level": 50,
                "auto_plan": False,
                "phases": [{"name": "练习", "duration_minutes": duration,
                            "max_external_noise": 100,
                            "mobile_equipment_type": "digital_piano"}],
                "request_id": f"lg-course-{course_id}"})
        self.post("/api/courses", {
            "id": "C-VOCAL", "name": "声乐班",
            "window_start": 1000, "window_end": 1040,
            "reachable_room_ids": ["R-103"], "max_source_level": 40,
            "auto_plan": False,
            "phases": [{"name": "发声练习", "duration_minutes": 40,
                        "max_external_noise": 100}],
            "request_id": "lg-course-C-VOCAL"})

        print("\n== 3. 没有实物器材时：房间固定设备清单不能代替，联合排法不可行 ==")
        no_units = self.post("/api/plans/generate", {"now": 990,
                                                     "request_id": "lg-plan-no-units"})
        self.check(no_units["status"] == "infeasible", "无器材时排法不可行")
        codes = {r["code"] for r in no_units["reasons"]}
        self.check("NO_USABLE_MOBILE_EQUIPMENT" in codes,
                   "不可行原因指出缺少可用移动器材（挡住哪些阶段）",
                   str(codes))
        blocked = {(r.get("course_id"), r.get("phase_index"))
                   for r in no_units["reasons"]
                   if r["code"] == "NO_USABLE_MOBILE_EQUIPMENT"}
        self.check(blocked == {("C-PIANO-A", 0), ("C-PIANO-B", 0)},
                   "被挡住的阶段是 C-PIANO-A/C-PIANO-B 的第 0 阶段", str(blocked))

        print("\n== 4. 新购一台电钢琴 EP-1（初始在 101）=> 声学排法因配送时间调整 ==")
        self.post("/api/equipment", {"id": "EP-1", "type": "digital_piano",
                                     "initial_room_id": "R-101",
                                     "request_id": "lg-equipment-ep1"})
        plan1 = self.post("/api/plans/generate", {"now": 990,
                                                  "request_id": "lg-plan-1"})
        self.check(plan1["status"] == "executable", "登记 EP-1 后排法可执行")
        by_course = {(a["course_id"], a["phase_index"]): a
                     for a in plan1["assignments"]}
        a_start = by_course[("C-PIANO-A", 0)]["start"]
        b_start = by_course[("C-PIANO-B", 0)]["start"]
        vocal_start = by_course[("C-VOCAL", 0)]["start"]
        print(f"  C-PIANO-A  {by_course[('C-PIANO-A', 0)]['room_id']} "
              f"[{a_start}, {by_course[('C-PIANO-A', 0)]['end']})  "
              f"C-PIANO-B  {by_course[('C-PIANO-B', 0)]['room_id']} "
              f"[{b_start}, {by_course[('C-PIANO-B', 0)]['end']})  "
              f"C-VOCAL  R-103 [{vocal_start}, "
              f"{by_course[('C-VOCAL', 0)]['end']})")
        print("  声学上两班本可 1000 并行（不同教室、系数 1/100，C-VOCAL 即如此），")
        print("  但一台琴 + 101->102 搬运 8 分钟，把 C-PIANO-B 调整到 1048。")
        self.check((a_start, vocal_start) == (1000, 1000),
                   "C-PIANO-A 与 C-VOCAL 按原声学排法 1000 开课")
        self.check(b_start == 1048,
                   "C-PIANO-B 因配送时间从 1000 调整到 1048", f"start={b_start}")
        self.check(by_course[("C-PIANO-B", 0)]["equipment_id"] == "EP-1"
                   and by_course[("C-PIANO-A", 0)]["equipment_id"] == "EP-1",
                   "两个需器材阶段都分配到实物 EP-1")
        self.check(len(plan1["deliveries"]) == 1, "生成一张配送单")
        dlv1 = plan1["deliveries"][0]
        self.check((dlv1["from_room_id"], dlv1["to_room_id"],
                    dlv1["planned_departure"], dlv1["planned_arrival"],
                    dlv1["transport_minutes"]) == ("R-101", "R-102", 1040, 1048, 8),
                   "配送单：EP-1 101->102 计划 1040 出发 1048 到达",
                   json.dumps(dlv1, ensure_ascii=False))
        self.check(dlv1["serve_course_id"] == "C-PIANO-B",
                   "配送单标注服务的课程阶段")

        print("\n== 5. 开课确认：必须用计划指定且已到房的空闲器材 ==")
        self.expect_error("POST", "/api/courses/C-PIANO-A/confirm-start", {
            "room_id": "R-101", "at_minute": 1000, "equipment_id": "EP-999",
            "station_id": "duty-1", "request_id": "lg-start-a-wrong"},
            "EQUIPMENT_PLAN_MISMATCH")
        start_a = self.post("/api/courses/C-PIANO-A/confirm-start", {
            "room_id": "R-101", "at_minute": 1000, "equipment_id": "EP-1",
            "station_id": "duty-1", "request_id": "lg-start-a"})
        self.check(start_a["actual"]["equipment_id"] == "EP-1"
                   and start_a["equipment"]["status"] == "in_use",
                   "C-PIANO-A 1000 开课，EP-1 登记为在用")
        self.expect_error("POST", "/api/courses/C-PIANO-B/confirm-start", {
            "room_id": "R-102", "at_minute": 1000, "equipment_id": "EP-1",
            "station_id": "duty-1", "request_id": "lg-start-b-early"},
            "EQUIPMENT_NOT_IDLE")
        # 没有注明移动器材的阶段按原规则办理：声乐班直接确认起止。
        start_v = self.post("/api/courses/C-VOCAL/confirm-start", {
            "room_id": "R-103", "at_minute": 1000,
            "station_id": "duty-1", "request_id": "lg-start-v"})
        self.check(start_v["actual"].get("equipment_id") is None
                   and start_v.get("equipment") is None,
                   "C-VOCAL 无器材需求，按原规则确认开课")
        self.post("/api/courses/C-VOCAL/confirm-end", {
            "phase_index": 0, "ended_at": 1040, "station_id": "duty-1",
            "request_id": "lg-end-v"})

        print("\n== 6. 同一分钟先确认下课释放，再按当前指令发出配送 ==")
        end_a = self.post("/api/courses/C-PIANO-A/confirm-end", {
            "phase_index": 0, "ended_at": 1040, "station_id": "duty-1",
            "request_id": "lg-end-a"})
        self.check(end_a["equipment"]["status"] == "idle"
                   and end_a["equipment"]["location_room_id"] == "R-101",
                   "C-PIANO-A 1040 下课，EP-1 在 101 释放")
        dep1 = self.post(f"/api/deliveries/{dlv1['id']}/depart", {
            "at_minute": 1040, "station_id": "porter-li",
            "request_id": "lg-depart-1"})
        self.check(dep1["delivery"]["status"] == "dispatched"
                   and dep1["equipment"]["status"] == "in_transit",
                   "同一分钟（1040）先结束使用再发出配送，EP-1 进入途中")

        print("\n== 7. 重新排课：已出发配送按原编号原目的地保留，未发出指令被替换 ==")
        self.post("/api/clock", {"now": 1042, "request_id": "lg-clock-1042"})
        self.post("/api/courses", {
            "id": "C-PIANO-D", "name": "电钢琴补习班",
            "window_start": 1042, "window_end": 1200,
            "reachable_room_ids": ["R-103"], "max_source_level": 50,
            "auto_plan": False,
            "phases": [{"name": "练习", "duration_minutes": 30,
                        "max_external_noise": 100,
                        "mobile_equipment_type": "digital_piano"}],
            "request_id": "lg-course-C-PIANO-D"})
        plan2 = self.post("/api/plans/generate", {"now": 1042,
                                                  "request_id": "lg-plan-2"})
        self.check(plan2["status"] == "executable", "1042 重新排课可执行")
        by_course2 = {(a["course_id"], a["phase_index"]): a
                      for a in plan2["assignments"]}
        self.check(by_course2[("C-PIANO-B", 0)]["start"] == 1048,
                   "新排法承接在途配送的预计到达：C-PIANO-B 仍 1048 开课")
        self.check(len(plan2["deliveries"]) == 1
                   and plan2["deliveries"][0]["from_room_id"] == "R-102"
                   and plan2["deliveries"][0]["to_room_id"] == "R-103"
                   and plan2["deliveries"][0]["planned_departure"] == 1088,
                   "新排法为 C-PIANO-D 生成新配送单（102->103，1088 出发）")
        dlv2 = plan2["deliveries"][0]
        old1 = self.get(f"/api/deliveries/{dlv1['id']}")["delivery"]
        self.check(old1["status"] == "dispatched"
                   and old1["to_room_id"] == "R-102",
                   "已出发的 DLV-1 仍按原编号原目的地等待签收")
        current = self.get("/api/deliveries/current")
        self.check(len(current["planned_instructions"]) == 1
                   and current["planned_instructions"][0]["id"] == dlv2["id"],
                   "当前指令查询：新排法的未发出配送")
        self.check(len(current["in_flight_deliveries"]) == 1
                   and current["in_flight_deliveries"][0]["id"] == dlv1["id"],
                   "当前指令查询：在途配送 DLV-1")

        print("\n== 8. 签收不得早于实际出发+搬运分钟；重新排课后签收并用于开课 ==")
        self.expect_error("POST", f"/api/deliveries/{dlv1['id']}/sign", {
            "at_minute": 1047, "station_id": "duty-2",
            "request_id": "lg-sign-1-early"}, "DELIVERY_SIGN_TOO_EARLY")
        sign1 = self.post(f"/api/deliveries/{dlv1['id']}/sign", {
            "at_minute": 1048, "station_id": "duty-2",
            "request_id": "lg-sign-1"})
        self.check(sign1["delivery"]["status"] == "signed"
                   and sign1["equipment"]["location_room_id"] == "R-102",
                   "DLV-1 在重新排课后按原编号原目的地签收（1048），EP-1 到 102")
        start_b = self.post("/api/courses/C-PIANO-B/confirm-start", {
            "room_id": "R-102", "at_minute": 1048, "equipment_id": "EP-1",
            "station_id": "duty-2", "request_id": "lg-start-b"})
        self.check(start_b["actual"]["equipment_id"] == "EP-1",
                   "C-PIANO-B 1048 用签收后的 EP-1 开课")

        print("\n== 9. 请求号幂等：重送返回首次结果，同号换内容拒绝，重启后仍有效 ==")
        status, replay = self.call("POST", f"/api/deliveries/{dlv1['id']}/sign", {
            "at_minute": 1048, "station_id": "duty-2",
            "request_id": "lg-sign-1"})
        self.check(status == 200 and replay["delivery"]["signed_at"] == 1048,
                   "同号同内容重送签收返回首次成功结果")
        self.expect_error("POST", f"/api/deliveries/{dlv1['id']}/sign", {
            "at_minute": 1049, "station_id": "duty-2",
            "request_id": "lg-sign-1"}, "IDEMPOTENCY_KEY_REUSED")
        self.restart()
        status, replay2 = self.call("POST", f"/api/deliveries/{dlv1['id']}/sign", {
            "at_minute": 1048, "station_id": "duty-2",
            "request_id": "lg-sign-1"})
        self.check(status == 200 and replay2["delivery"]["id"] == dlv1["id"],
                   "重启后同号重送仍返回首次受理结果")
        eq_view = self.get("/api/equipment/EP-1")["equipment"]
        self.check(eq_view["status"] == "in_use"
                   and eq_view["location_room_id"] == "R-102",
                   "重启后器材占用状态保留（EP-1 在 102 用于 C-PIANO-B）")

        print("\n== 10. 逾期未确认结束的器材暂不可纳入新排法 ==")
        self.post("/api/clock", {"now": 1089, "request_id": "lg-clock-1089"})
        eq_overdue = self.get("/api/equipment/EP-1")["equipment"]
        self.check(eq_overdue["overdue"] is True
                   and eq_overdue["overdue_reason"] == "USE_END_OVERDUE",
                   "EP-1 预计 1088 结束未确认，查询显示逾期")
        plan3 = self.post("/api/plans/generate", {"now": 1089,
                                                  "request_id": "lg-plan-3"})
        self.check(plan3["status"] == "infeasible"
                   and any(r["code"] == "NO_USABLE_MOBILE_EQUIPMENT"
                           and r.get("course_id") == "C-PIANO-D"
                           for r in plan3["reasons"]),
                   "逾期器材不纳入新排法：C-PIANO-D 被挡住并点名")
        dlv2_view = self.get(f"/api/deliveries/{dlv2['id']}")["delivery"]
        self.check(dlv2_view["status"] == "planned",
                   "求解失败不替换现行指令（DLV-2 仍可执行）")
        self.post("/api/courses/C-PIANO-B/confirm-end", {
            "phase_index": 0, "ended_at": 1089, "station_id": "duty-2",
            "request_id": "lg-end-b"})
        plan4 = self.post("/api/plans/generate", {"now": 1089,
                                                  "request_id": "lg-plan-4"})
        self.check(plan4["status"] == "executable", "确认结束后重新排课可执行")
        dlv3 = plan4["deliveries"][0]
        self.check((dlv3["from_room_id"], dlv3["to_room_id"],
                    dlv3["planned_departure"], dlv3["planned_arrival"])
                   == ("R-102", "R-103", 1089, 1095),
                   "新配送单 DLV-3：102->103，1089 出发 1095 到达")
        self.expect_error("POST", f"/api/deliveries/{dlv2['id']}/depart", {
            "at_minute": 1089, "station_id": "porter-li",
            "request_id": "lg-depart-2-stale"}, "DELIVERY_INSTRUCTION_STALE")
        dep3 = self.post(f"/api/deliveries/{dlv3['id']}/depart", {
            "at_minute": 1089, "station_id": "porter-li",
            "request_id": "lg-depart-3"})
        self.check(dep3["delivery"]["status"] == "dispatched",
                   "DLV-3 按当前指令 1089 发出")
        self.post(f"/api/deliveries/{dlv3['id']}/sign", {
            "at_minute": 1095, "station_id": "duty-3",
            "request_id": "lg-sign-3"})
        start_d = self.post("/api/courses/C-PIANO-D/confirm-start", {
            "room_id": "R-103", "at_minute": 1095, "equipment_id": "EP-1",
            "station_id": "duty-3", "request_id": "lg-start-d"})
        self.check(start_d["actual"]["equipment_id"] == "EP-1",
                   "C-PIANO-D 1095 用 EP-1 开课")
        self.post("/api/courses/C-PIANO-D/confirm-end", {
            "phase_index": 0, "ended_at": 1125, "station_id": "duty-3",
            "request_id": "lg-end-d"})

        print("\n== 11. 转场间隙：先确认上一阶段结束，间隙办理配送，再确认下一阶段到房 ==")
        self.post("/api/clock", {"now": 1125, "request_id": "lg-clock-1125"})
        self.post("/api/courses", {
            "id": "C-PIANO-E", "name": "电钢琴进阶课（两阶段）",
            "window_start": 1130, "window_end": 1220,
            "reachable_room_ids": ["R-103", "R-101"], "max_source_level": 50,
            "transition_minutes": 5, "auto_plan": False,
            "phases": [
                {"name": "基本功", "duration_minutes": 20,
                 "max_external_noise": 100, "transition_allowed": True,
                 "mobile_equipment_type": "digital_piano"},
                {"name": "曲目", "duration_minutes": 20,
                 "max_external_noise": 100,
                 "mobile_equipment_type": "digital_piano"},
            ], "request_id": "lg-course-C-PIANO-E"})
        # C-F occupies R-103 from 1150, so C-PIANO-E's second phase moves to
        # R-101 and the piano must travel in the transition gap.
        self.post("/api/courses", {
            "id": "C-CHOIR", "name": "合唱团",
            "window_start": 1150, "window_end": 1190,
            "reachable_room_ids": ["R-103"], "max_source_level": 40,
            "auto_plan": False,
            "phases": [{"name": "排练", "duration_minutes": 40,
                        "max_external_noise": 100}],
            "request_id": "lg-course-C-CHOIR"})
        plan5 = self.post("/api/plans/generate", {"now": 1125,
                                                  "request_id": "lg-plan-5"})
        self.check(plan5["status"] == "executable", "1125 联合排课可执行")
        by_course5 = {(a["course_id"], a["phase_index"]): a
                      for a in plan5["assignments"]}
        e0 = by_course5[("C-PIANO-E", 0)]
        e1 = by_course5[("C-PIANO-E", 1)]
        print(f"  C-PIANO-E 阶段0 {e0['room_id']} [{e0['start']}, {e0['end']})  "
              f"阶段1 {e1['room_id']} [{e1['start']}, {e1['end']})")
        self.check((e0["room_id"], e0["start"], e0["end"]) == ("R-103", 1130, 1150)
                   and (e1["room_id"], e1["start"], e1["end"]) == ("R-101", 1162, 1182),
                   "阶段0 在 103，阶段1 因配送 12 分钟排在 101 的 1162")
        dlv4 = plan5["deliveries"][0]
        self.check((dlv4["from_room_id"], dlv4["to_room_id"],
                    dlv4["planned_departure"], dlv4["planned_arrival"])
                   == ("R-103", "R-101", 1150, 1162),
                   "转场间隙配送单：103->101，1150 出发 1162 到达")
        self.post("/api/courses/C-PIANO-E/confirm-start", {
            "room_id": "R-103", "at_minute": 1130, "equipment_id": "EP-1",
            "station_id": "duty-4", "request_id": "lg-start-e0"})
        end_e0 = self.post("/api/courses/C-PIANO-E/confirm-end", {
            "phase_index": 0, "ended_at": 1150, "end_phase_only": True,
            "station_id": "duty-4", "request_id": "lg-end-e0"})
        self.check(end_e0["phase_only"] is True
                   and end_e0["course"]["runtime_state"] == "active"
                   and end_e0["equipment"]["status"] == "idle",
                   "先确认阶段0实际结束（课程未结束），EP-1 在 103 释放")
        self.post(f"/api/deliveries/{dlv4['id']}/depart", {
            "at_minute": 1150, "station_id": "porter-li",
            "request_id": "lg-depart-4"})
        self.post(f"/api/deliveries/{dlv4['id']}/sign", {
            "at_minute": 1162, "station_id": "duty-4",
            "request_id": "lg-sign-4"})
        trans_e = self.post("/api/courses/C-PIANO-E/confirm-transition", {
            "from_phase_index": 0, "to_phase_index": 1, "to_room_id": "R-101",
            "arrived_at": 1162, "equipment_id": "EP-1",
            "station_id": "duty-4", "request_id": "lg-transition-e"})
        self.check(trans_e["actual"]["equipment_id"] == "EP-1"
                   and trans_e["actual"]["started_at"] == 1162,
                   "转场确认：阶段1 于 1162 在 101 用已到房的 EP-1 开始")
        self.post("/api/courses/C-PIANO-E/confirm-end", {
            "phase_index": 1, "ended_at": 1182, "station_id": "duty-4",
            "request_id": "lg-end-e1"})

        print("\n== 12. 全景查询：器材位置/占用、配送台账、当前指令 ==")
        eq_final = self.get("/api/equipment/EP-1")["equipment"]
        self.check(eq_final["status"] == "idle"
                   and eq_final["location_room_id"] == "R-101",
                   "EP-1 最终空闲在 101")
        event_kinds = [e["kind"] for e in eq_final["events"]]
        for expected in ("equipment_registered", "equipment_use_start",
                         "equipment_use_end", "delivery_departed", "delivery_signed"):
            self.check(expected in event_kinds, f"器材事件流保留 {expected}")
        ledger = self.get("/api/deliveries?equipment_id=EP-1")["deliveries"]
        by_status = {}
        for d in ledger:
            by_status.setdefault(d["status"], []).append(d["id"])
        self.check(len(by_status.get("signed", [])) == 3
                   and len(by_status.get("superseded", [])) == 1,
                   "配送台账：3 张已签收 + 1 张被重排替换",
                   json.dumps(by_status, ensure_ascii=False))
        current_final = self.get("/api/deliveries/current")
        self.check(current_final["planned_instructions"] == []
                   and current_final["in_flight_deliveries"] == [],
                   "全部课程结束后无待执行指令")
        latest = self.get("/api/plans/latest")["plan"]
        self.check(latest["status"] == "executable"
                   and latest["id"] == plan5["plan_id"],
                   "最新可执行方案仍是 1125 的联合排法")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", type=Path, default=None,
                        help="JSON state path (default: a fresh temp directory)")
    args = parser.parse_args(argv)

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.state is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="logistics-demo-")
        state_path = Path(temp_dir.name) / "logistics-state.json"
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
