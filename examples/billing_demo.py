#!/usr/bin/env python3
"""Rerunnable end-to-end billing demo for the district youth center.

This script starts the *real* stdlib HTTP service in-process (ephemeral port,
fresh JSON state), drives every step over HTTP exactly like a finance
workstation would, restarts the service against the same state file to prove
persistence, and checks the headline story:

  1. One family (F-WANG) has two non-overlapping billing periods P1/P2.
  2. The family has a semester subsidy of 500 fen shared across both periods.
     Initial attendance is 60 minutes of a 10-fen/min eligible course in each
     period.  Subsidy allocation in start order gives P1 the whole 500 fen
     (P1 original bill: gross 600 - subsidy 500 = 100 fen receivable) and P2
     no subsidy (P2 original bill: 600 fen receivable).
  3. Finance collects both original bills in full.
  4. The teacher corrects P1 attendance from 60 to 30 minutes.  P1's
     fragment only consumes 300 fen of subsidy, so 200 fen moves to P2:
     P2's reassessed fee drops 600 -> 400 while 600 fen was already received,
     producing a -200 fen refund balance on the SECOND period.
  5. Finance registers the refunds (referencing the original receipts) and
     the ledger settles; over-limit and duplicate-request attempts are
     rejected.

Run:
    python3 examples/billing_demo.py
    python3 examples/billing_demo.py --state /tmp/billing-demo-state.json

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
        # The demo prints its own narrative; keep the stdlib access log quiet.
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

    def expect_error(self, method: str, path: str, body: dict[str, Any],
                     code: str) -> dict[str, Any]:
        status, payload = self.call(method, path, body)
        actual = (payload.get("error") or {}).get("code")
        self.check(status == 409 or status == 400 or status == 404,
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
        print("BILLING DEMO OK — 两期账单核对与跨期补助再分配退款故事成立。")
        return 0

    # -- the scenario ------------------------------------------------------
    def _run(self) -> None:
        print("== 0. 健康检查与接口目录 ==")
        health = self.get("/health")
        self.check(health["ok"] is True, "GET /health ok")
        catalog = self.get("/api")
        self.check(any("billing/bills/issue" in e for e in catalog["endpoints"]),
                   "API catalog lists billing endpoints")

        print("\n== 1. 固定学期设置：时钟、房间、课程（沿用排课服务的确认模型）==")
        self.post("/api/clock", {"now": 990, "request_id": "demo-clock-1"})
        self.post("/api/rooms", {"id": "R-PIANO", "name": "钢琴房",
                                 "equipment_types": ["piano"],
                                 "request_id": "demo-room-piano"})
        self.post("/api/rooms", {"id": "R-VIOLIN", "name": "小提琴房",
                                 "equipment_types": ["violin"],
                                 "request_id": "demo-room-violin"})
        self.post("/api/courses", {
            "id": "C-PIANO", "name": "钢琴启蒙",
            "window_start": 1000, "window_end": 1120, "duration_minutes": 60,
            "equipment_type": "piano", "reachable_room_ids": ["R-PIANO"],
            "max_source_level": 80,
            "phases": [{"name": "基础练习", "duration_minutes": 60,
                        "max_external_noise": 100}],
            "request_id": "demo-course-piano",
        })
        self.post("/api/courses", {
            "id": "C-VIOLIN", "name": "小提琴进阶",
            "window_start": 1000, "window_end": 1120, "duration_minutes": 60,
            "equipment_type": "violin", "reachable_room_ids": ["R-VIOLIN"],
            "max_source_level": 80,
            "phases": [{"name": "合奏练习", "duration_minutes": 60,
                        "max_external_noise": 100}],
            "request_id": "demo-course-violin",
        })

        print("\n== 2. 开学登记：两个不重叠账期、家庭补助额、学员归属、报名、单价与补助资格 ==")
        self.post("/api/billing/periods", {
            "id": "P1", "name": "2026 秋季第一期", "start": 1000, "end": 1060,
            "request_id": "demo-period-p1"})
        self.post("/api/billing/periods", {
            "id": "P2", "name": "2026 秋季第二期", "start": 1060, "end": 1120,
            "request_id": "demo-period-p2"})
        # Overlapping period must be refused.
        self.expect_error("POST", "/api/billing/periods", {
            "id": "P-X", "start": 1050, "end": 1070,
            "request_id": "demo-period-overlap"}, "PERIOD_OVERLAPS")

        self.post("/api/billing/families", {
            "id": "F-WANG", "name": "王小明家庭", "subsidy_cents": 500,
            "note": "整个学期共用 5.00 元补助", "request_id": "demo-family-wang"})
        self.post("/api/billing/students", {
            "id": "S-MING", "name": "王小明", "family_id": "F-WANG",
            "request_id": "demo-student-ming"})
        self.post("/api/billing/enrollments", {
            "student_id": "S-MING", "course_id": "C-PIANO",
            "request_id": "demo-enroll-piano"})
        self.post("/api/billing/enrollments", {
            "student_id": "S-MING", "course_id": "C-VIOLIN",
            "request_id": "demo-enroll-violin"})
        self.post("/api/billing/price-book", {
            "course_id": "C-PIANO", "unit_price_cents": 10,
            "subsidy_eligible": True, "request_id": "demo-price-piano"})
        self.post("/api/billing/price-book", {
            "course_id": "C-VIOLIN", "unit_price_cents": 10,
            "subsidy_eligible": True, "request_id": "demo-price-violin"})
        print("  单价 10 分/分钟（0.10 元/分钟），两门课均符合补助；家庭学期补助 500 分。")

        print("\n== 3. 值班员确认阶段开始与结束（转场/下课确认是计费阶段的事实来源）==")
        self.post("/api/courses/C-PIANO/confirm-start", {
            "room_id": "R-PIANO", "at_minute": 1000, "station_id": "duty-1",
            "request_id": "demo-start-piano"})
        self.post("/api/courses/C-PIANO/confirm-end", {
            "phase_index": 0, "ended_at": 1060, "station_id": "duty-1",
            "request_id": "demo-end-piano"})
        self.post("/api/courses/C-VIOLIN/confirm-start", {
            "room_id": "R-VIOLIN", "at_minute": 1060, "station_id": "duty-1",
            "request_id": "demo-start-violin"})
        self.post("/api/courses/C-VIOLIN/confirm-end", {
            "phase_index": 0, "ended_at": 1120, "station_id": "duty-1",
            "request_id": "demo-end-violin"})

        print("\n== 4. 老师按学员+实际阶段登记在场区间（整组；随后可整组更正/清空）==")
        att_p1 = self.post("/api/billing/attendance", {
            "student_id": "S-MING", "course_id": "C-PIANO", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 1060}],
            "station_id": "teacher-li", "request_id": "demo-att-piano-v1"})
        att_p2 = self.post("/api/billing/attendance", {
            "student_id": "S-MING", "course_id": "C-VIOLIN", "phase_index": 0,
            "intervals": [{"start": 1060, "end": 1120}],
            "station_id": "teacher-li", "request_id": "demo-att-violin-v1"})
        self.check(att_p1["revision"] == 1 and len(att_p1["current_fragments"]) == 1,
                   "P1 出勤组首次登记并切出 1 个账期片段")
        self.check(att_p2["current_fragments"][0]["minutes"] == 60,
                   "P2 出勤片段 60 分钟")

        print("\n== 5. 账期结束后开出两期原账单（当时证据快照，之后不可变）==")
        self.post("/api/clock", {"now": 1125, "request_id": "demo-clock-close"})
        # Issuing before close is rejected: move clock back? Instead verify the
        # guard already exists via a fresh period below in unit tests; here the
        # clock is past both ends.
        bill_p1 = self.post("/api/billing/bills/issue", {
            "family_id": "F-WANG", "period_id": "P1",
            "station_id": "finance-zhang", "note": "秋季第一期原账单",
            "request_id": "demo-bill-p1"})["bill"]
        bill_p2 = self.post("/api/billing/bills/issue", {
            "family_id": "F-WANG", "period_id": "P2",
            "station_id": "finance-zhang", "note": "秋季第二期原账单",
            "request_id": "demo-bill-p2"})["bill"]
        t1, t2 = bill_p1["totals"], bill_p2["totals"]
        print(f"  原账单 P1 {bill_p1['id']}: 课时 {t1['minutes']} 分钟, "
              f"原价 {yuan(t1['gross_cents'])}, 补助 {yuan(t1['subsidy_cents'])}, "
              f"应收 {yuan(t1['net_cents'])}")
        print(f"  原账单 P2 {bill_p2['id']}: 课时 {t2['minutes']} 分钟, "
              f"原价 {yuan(t2['gross_cents'])}, 补助 {yuan(t2['subsidy_cents'])}, "
              f"应收 {yuan(t2['net_cents'])}")
        self.check((t1["minutes"], t1["gross_cents"], t1["subsidy_cents"], t1["net_cents"])
                   == (60, 600, 500, 100),
                   "P1 原账单：60 分钟 / 6.00 元 / 补助 5.00 元 / 应收 1.00 元")
        self.check((t2["minutes"], t2["gross_cents"], t2["subsidy_cents"], t2["net_cents"])
                   == (60, 600, 0, 600),
                   "P2 原账单：60 分钟 / 6.00 元 / 补助 0 / 应收 6.00 元")
        alloc_order = [(x["course_id"], x["period_id"], x["subsidy_allocated_cents"])
                       for x in bill_p1["subsidy_allocation"]]
        self.check(alloc_order == [("C-PIANO", "P1", 500), ("C-VIOLIN", "P2", 0)],
                   "补助按 (起始分钟,课程编号,阶段序号,学员编号) 全局分配，P1 先吃满 500 分",
                   str(alloc_order))

        print("\n== 6. 业务请求号幂等：重送返回首次结果；同号换内容拒绝 ==")
        status, replay = self.call("POST", "/api/billing/bills/issue", {
            "family_id": "F-WANG", "period_id": "P1",
            "station_id": "finance-zhang", "note": "秋季第一期原账单",
            "request_id": "demo-bill-p1"})
        self.check(status == 200 and replay["bill"]["id"] == bill_p1["id"],
                   "相同请求号重送 P1 出账返回同一张原账单")
        self.expect_error("POST", "/api/billing/bills/issue", {
            "family_id": "F-WANG", "period_id": "P1",
            "station_id": "finance-zhang", "note": "被篡改的不同内容",
            "request_id": "demo-bill-p1"}, "IDEMPOTENCY_KEY_REUSED")
        # One original bill per family/period even with a new request number.
        self.expect_error("POST", "/api/billing/bills/issue", {
            "family_id": "F-WANG", "period_id": "P1", "request_id": "demo-bill-p1-again"},
            "BILL_ALREADY_ISSUED")

        print("\n== 7. 财务为两期分别登记分次实收（各期分别结算）==")
        pay_p1 = self.post("/api/billing/payments", {
            "family_id": "F-WANG", "period_id": "P1", "kind": "receipt",
            "amount_cents": 100, "id": "RCP-P1-1", "method": "bank_transfer",
            "station_id": "finance-li", "request_id": "demo-pay-p1"})
        pay_p2 = self.post("/api/billing/payments", {
            "family_id": "F-WANG", "period_id": "P2", "kind": "receipt",
            "amount_cents": 600, "id": "RCP-P2-1", "method": "bank_transfer",
            "station_id": "finance-li", "request_id": "demo-pay-p2"})
        self.check(pay_p1["ledger"]["state"] == "settled"
                   and pay_p2["ledger"]["state"] == "settled",
                   "两期原账单均按原应收收清")
        self.expect_error("POST", "/api/billing/payments", {
            "family_id": "F-WANG", "period_id": "P1", "kind": "receipt",
            "amount_cents": 1, "request_id": "demo-pay-p1-over"},
            "NO_RECEIVABLE_BALANCE")

        print("\n== 8. 重启服务：状态文件持久化，账单/收款/幂等记录均可继续办理 ==")
        self.restart()
        bills_after = self.get("/api/billing/bills?family_id=F-WANG")["bills"]
        self.check({b["id"] for b in bills_after} == {bill_p1["id"], bill_p2["id"]},
                   "重启后两张原账单仍在")
        pays_after = self.get("/api/billing/payments?family_id=F-WANG")["payments"]
        self.check({p["id"] for p in pays_after} == {"RCP-P1-1", "RCP-P2-1"},
                   "重启后两笔原收款仍在")
        status, replay_pay = self.call("POST", "/api/billing/payments", {
            "family_id": "F-WANG", "period_id": "P2", "kind": "receipt",
            "amount_cents": 600, "id": "RCP-P2-1", "method": "bank_transfer",
            "station_id": "finance-li", "request_id": "demo-pay-p2"})
        self.check(status == 200 and replay_pay["payment"]["id"] == "RCP-P2-1",
                   "重启后重送同一收款请求号仍查到首次受理结果（不重复入账）")

        print("\n== 9. 老师整组更正前一期 P1 出勤：60 分钟 -> 30 分钟（新请求号，revision=2）==")
        corrected = self.post("/api/billing/attendance", {
            "student_id": "S-MING", "course_id": "C-PIANO", "phase_index": 0,
            "intervals": [{"start": 1000, "end": 1030}],
            "station_id": "teacher-li", "note": "学生 10:30 提前离开",
            "request_id": "demo-att-piano-v2"})
        self.check(corrected["revision"] == 2
                   and corrected["current_fragments"][0]["minutes"] == 30,
                   "P1 出勤整组更正为 30 分钟")

        print("\n== 10. 查 P2 原账单的当前核定与变化：补助跨期再分配，第二期出现退款余额 ==")
        rec_p2 = self.get(f"/api/billing/bills/{bill_p2['id']}/reconciliation")["reconciliation"]
        rec_p1 = self.get(f"/api/billing/bills/{bill_p1['id']}/reconciliation")["reconciliation"]
        print(f"  P2 原账单快照: 原价 {yuan(rec_p2['bill_totals']['gross_cents'])} / "
              f"补助 {yuan(rec_p2['bill_totals']['subsidy_cents'])} / "
              f"应收 {yuan(rec_p2['bill_totals']['net_cents'])}")
        print(f"  P2 当前核定 : 课时 {rec_p2['current_totals']['minutes']} 分钟 / "
              f"原价 {yuan(rec_p2['current_totals']['gross_cents'])} / "
              f"补助 {yuan(rec_p2['current_totals']['subsidy_cents'])} / "
              f"核定课费 {yuan(rec_p2['current_totals']['net_cents'])}")
        print(f"  P2 费用变化 : 补助 +{yuan(rec_p2['delta']['subsidy_cents'])}，"
              f"核定课费 {yuan(rec_p2['delta']['net_cents'])}；"
              f"净实收 {yuan(rec_p2['payments']['net_received_cents'])}，"
              f"当前余额 {yuan(rec_p2['balance_cents'])}（负数=应退）")
        self.check(rec_p2["current_totals"]["subsidy_cents"] == 200
                   and rec_p2["current_totals"]["net_cents"] == 400,
                   "P2 当前补助因 P1 更正而变为 2.00 元，核定课费 4.00 元")
        self.check(rec_p2["delta"]["net_cents"] == -200
                   and rec_p2["balance_cents"] == -200,
                   "P2 在已收 6.00 元后产生 -2.00 元退款余额")
        change_keys = {(c["kind"], c.get("group_key")) for c in rec_p2["changes"]}
        self.check(("attendance_corrected", "S-MING::C-PIANO::phase0") in change_keys,
                   "P2 对账关联到前一期 P1 的出勤更正（跨期补助再分配的依据）")
        print("  P2 对账变化明细:")
        for change in rec_p2["changes"]:
            target = change.get("group_key") or change.get("course_id") or ""
            rev = (f" rev {change.get('bill_revision')}->"
                   f"{change.get('current_revision')}"
                   if change.get("bill_revision") is not None else "")
            print(f"    - {change['kind']} {target}{rev}")
        print(f"  P1 当前核定 : 课时 {rec_p1['current_totals']['minutes']} 分钟 / "
              f"原价 {yuan(rec_p1['current_totals']['gross_cents'])} / "
              f"补助 {yuan(rec_p1['current_totals']['subsidy_cents'])} / "
              f"核定课费 {yuan(rec_p1['current_totals']['net_cents'])}；"
              f"余额 {yuan(rec_p1['balance_cents'])}")
        self.check(rec_p1["current_totals"]["net_cents"] == 0
                   and rec_p1["balance_cents"] == -100,
                   "P1 更正后核定 0 元，已收 1.00 元 -> 应退 1.00 元（余额由应收反转为应退）")

        # Original bills are immutable.
        original_p1 = self.get(f"/api/billing/bills/{bill_p1['id']}")["bill"]
        original_p2 = self.get(f"/api/billing/bills/{bill_p2['id']}")["bill"]
        self.check(original_p1["totals"]["net_cents"] == 100
                   and original_p2["totals"]["net_cents"] == 600,
                   "两张原账单金额与当时依据保持不变")

        print("\n== 11. 退款约束：单笔不超过当时应退、引用同期原收款、累计不超该笔实收 ==")
        self.expect_error("POST", "/api/billing/refunds", {
            "family_id": "F-WANG", "period_id": "P2", "amount_cents": 201,
            "source_payment_id": "RCP-P2-1", "request_id": "demo-ref-p2-too-big"},
            "REFUND_EXCEEDS_REFUNDABLE")
        self.expect_error("POST", "/api/billing/refunds", {
            "family_id": "F-WANG", "period_id": "P2", "amount_cents": 200,
            "source_payment_id": "RCP-NOPE", "request_id": "demo-ref-p2-bad-source"},
            "NOT_FOUND")
        ref_p2 = self.post("/api/billing/refunds", {
            "family_id": "F-WANG", "period_id": "P2", "amount_cents": 200,
            "source_payment_id": "RCP-P2-1", "id": "RFD-P2-1",
            "method": "original_route", "station_id": "finance-li",
            "note": "P1 更正释放补助，P2 原路退差", "request_id": "demo-ref-p2"})
        self.check(ref_p2["ledger"]["balance_cents"] == 0
                   and ref_p2["ledger"]["state"] == "settled",
                   "P2 引用 RCP-P2-1 原路退款 2.00 元后结清")
        ref_p1 = self.post("/api/billing/refunds", {
            "family_id": "F-WANG", "period_id": "P1", "amount_cents": 100,
            "source_payment_id": "RCP-P1-1", "id": "RFD-P1-1",
            "method": "original_route", "station_id": "finance-li",
            "request_id": "demo-ref-p1"})
        self.check(ref_p1["ledger"]["balance_cents"] == 0,
                   "P1 引用 RCP-P1-1 原路退款 1.00 元后结清")
        # Balance is now zero: any further refund is refused even though the
        # source receipt still has nominal headroom.
        self.expect_error("POST", "/api/billing/refunds", {
            "family_id": "F-WANG", "period_id": "P2", "amount_cents": 1,
            "source_payment_id": "RCP-P2-1", "request_id": "demo-ref-p2-extra"},
            "NO_REFUNDABLE_BALANCE")

        print("\n== 12. 财务最终核对：同一家庭两期账单全景 ==")
        family = self.get("/api/billing/families/F-WANG")
        print(f"  家庭 {family['family']['name']}（补助额 "
              f"{yuan(family['family']['subsidy_cents'])}，学期剩余补助 "
              f"{yuan(family['assessment']['subsidy_remaining_cents'])}）")
        header = f"  {'账期':<6}{'原账单应收':>12}{'当前课时':>8}{'当前原价':>10}" \
                 f"{'当前补助':>10}{'当前核定':>10}{'净实收':>10}{'余额':>10}"
        print(header)
        by_period = {row["period_id"]: row for row in family["assessment"]["periods"]}
        for bill in sorted(family["bills"], key=lambda b: b["period_id"]):
            row = by_period[bill["period_id"]]
            print(f"  {bill['period_id']:<6}{yuan(bill['totals']['net_cents']):>12}"
                  f"{row['minutes']:>8}{yuan(row['gross_cents']):>10}"
                  f"{yuan(row['subsidy_cents']):>10}{yuan(row['net_cents']):>10}"
                  f"{yuan(row['payments']['net_received_cents']):>10}"
                  f"{yuan(row['balance_cents']):>10}")
        self.check(all(row["balance_cents"] == 0 for row in family["assessment"]["periods"]),
                   "两期最终余额均为 0（收退款与重新核定完全对齐）")
        event_kinds = [e["kind"] for e in self.get("/api/billing/events")["events"]]
        for expected in ("bill_issued", "attendance_group_updated",
                        "payment_receipt_registered", "payment_refund_registered"):
            self.check(expected in event_kinds, f"审计事件保留 {expected}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--state", type=Path, default=None,
                        help="JSON state path (default: a fresh temp directory)")
    args = parser.parse_args(argv)

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.state is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="billing-demo-")
        state_path = Path(temp_dir.name) / "billing-state.json"
    else:
        state_path = args.state
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if state_path.exists():
            state_path.unlink()  # the demo is a reproducible walkthrough, not an append log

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
