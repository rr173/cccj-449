"""Semester billing: settle course fees from actual practice minutes.

Domain model (see README "课费结算" section)
-------------------------------------------
* A semester has several non-overlapping billing periods using integer
  minutes and half-open intervals ``[start, end)``.
* At semester opening the centre fixes, once and for all for the billing
  books: each course's positive per-minute price in integer fen (cents),
  whether that course is subsidy-eligible, students and the families they
  belong to, enrollments, and each family's semester subsidy amount
  (a non-negative integer number of fen).
* Teachers register one whole group of presence intervals per
  ``(student, course, phase)`` actual practice stage.  A later write with the
  same natural key replaces the whole group; an empty group withdraws the
  attendance.
* A stage is billable only when the duty officer has confirmed both its
  start and its end (a transition confirmation closes the previous stage).
  Billable minutes are the intersection of the union of registered presence
  intervals with the stage's actual ``[started_at, ended_at)`` span, split at
  billing-period boundaries.  Minutes outside every period are not billed.
* Each family's subsidy is shared across the whole semester.  Qualified
  chargeable fragments are ordered by ``(start, course_id, phase_index,
  student_id)`` and each fragment consumes ``min(remaining subsidy,
  fragment gross)``.  Recomputing after a correction re-runs this global
  allocation, so subsidy can move between periods.
* One immutable original bill per family/period is issued after the period
  closes.  Later evidence changes never mutate the bill; the reconciliation
  view compares the snapshot with the current reassessment.
* Receipts and refunds are settled per family/period against the current
  assessed net fee.  A receipt is accepted only while the balance is positive
  and never exceeds it; a refund only while the balance is negative and never
  exceeds the refundable magnitude; cumulative refunds against one original
  receipt never exceed that receipt.

Everything here is integer arithmetic; the module never uses floats for
money or minutes.
"""

from __future__ import annotations

import copy
import time
from typing import Any

from .errors import ApiError, BadRequest, Conflict, NotFound
from .rational_utils import parse_int
from .time_utils import parse_minute

BILLING_SCHEMA_VERSION = 1

# State sections added to the Service state document.
BILLING_STATE_KEYS = (
    "billing_periods",
    "billing_families",
    "billing_students",
    "billing_enrollments",
    "billing_price_book",
    "billing_attendance",
    "billing_bills",
    "billing_payments",
    "billing_events",
)


# ---------------------------------------------------------------------------
# Small normalization helpers
# ---------------------------------------------------------------------------

def require_request_id(payload: dict[str, Any]) -> str:
    request_id = str(payload.get("request_id") or payload.get("request-id") or "").strip()
    if not request_id:
        raise ApiError(
            400,
            "REQUEST_ID_REQUIRED",
            "every billing write must carry a business request_id "
            "(body field 'request_id' or 'Idempotency-Key' header)",
        )
    return request_id


def as_bool(value: Any, field: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "on"}:
        return True
    if text in {"false", "0", "no", "n", "off", ""}:
        return False
    raise BadRequest(f"{field} must be a boolean")


def normalize_cents(value: Any, field: str, *, minimum: int = 0,
                    maximum: int = 10**12) -> int:
    return parse_int(value, field, minimum=minimum, maximum=maximum)


def normalize_interval(raw: Any, field: str) -> dict[str, int]:
    """Normalize one ``[start, end)`` interval as ``{start, end}``."""
    if isinstance(raw, dict):
        start_raw = raw.get("start", raw.get("start_minute", raw.get("from", raw.get("begin"))))
        end_raw = raw.get("end", raw.get("end_minute", raw.get("to", raw.get("finish"))))
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        start_raw, end_raw = raw
    else:
        raise BadRequest(f"{field} must be an object with start/end or a [start, end] pair")
    start = parse_minute(start_raw, f"{field}.start", minimum=-10**12)
    end = parse_minute(end_raw, f"{field}.end", minimum=-10**12)
    if end <= start:
        raise BadRequest(f"{field} must be a non-empty half-open interval [start, end)")
    return {"start": start, "end": end}


def normalize_intervals(raw: Any, field: str = "intervals") -> list[dict[str, int]]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        raise BadRequest(f"{field} must be a list of [start, end) intervals")
    intervals = [normalize_interval(item, f"{field}[{index}]")
                 for index, item in enumerate(raw)]
    intervals.sort(key=lambda item: (item["start"], item["end"]))
    return intervals


def merge_intervals(intervals: list[dict[str, int]] | list[tuple[int, int]]) -> list[dict[str, int]]:
    """Union of half-open intervals; touching intervals are merged."""
    ordered = sorted((int(item["start"] if isinstance(item, dict) else item[0]),
                      int(item["end"] if isinstance(item, dict) else item[1]))
                     for item in intervals)
    merged: list[list[int]] = []
    for start, end in ordered:
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return [{"start": start, "end": end} for start, end in merged]


def enrollment_key(student_id: str, course_id: str) -> str:
    return f"{student_id}::{course_id}"


def enrollment_periods(enrollment: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalized seat-holding periods of an enrollment record.

    A student may hold a seat in the same class during several disjoint
    windows (e.g. swapped out and later back in across two swap campaigns),
    so swap-touched records carry ``validity_periods``.  Plain records only
    have the scalar ``valid_from_minute``/``valid_until_minute`` bounds.
    Returns ``[{"valid_from_minute": int|None, "valid_until_minute": int|None}]``.
    """
    raw = enrollment.get("validity_periods")
    if raw is not None:
        return [{"valid_from_minute": p.get("valid_from_minute"),
                 "valid_until_minute": p.get("valid_until_minute")}
                for p in raw]
    return [{"valid_from_minute": enrollment.get("valid_from_minute"),
             "valid_until_minute": enrollment.get("valid_until_minute")}]


def attendance_key(student_id: str, course_id: str, phase_index: int) -> str:
    return f"{student_id}::{course_id}::phase{int(phase_index)}"


def bill_for_family_period(state: dict[str, Any], family_id: str,
                            period_id: str) -> dict[str, Any] | None:
    for bill in state.get("billing_bills", {}).values():
        if bill.get("family_id") == family_id and bill.get("period_id") == period_id:
            return bill
    return None


# ---------------------------------------------------------------------------
# Pure recomputation over the persisted business state
# ---------------------------------------------------------------------------

def resolve_stage(state: dict[str, Any], course_id: str,
                  phase_index: int) -> dict[str, Any] | None:
    """Return the duty-confirmed actual stage span, or None when absent."""
    actual = (state.get("phase_actuals", {})
              .get(str(course_id), {})
              .get(str(int(phase_index))))
    if not isinstance(actual, dict):
        return None
    start = actual.get("started_at")
    end = actual.get("ended_at")
    if start is None or end is None:
        return {
            "actual_id": actual.get("id"),
            "started_at": start,
            "ended_at": None,
            "billable": False,
            "reason": "STAGE_END_NOT_CONFIRMED",
        }
    start_i, end_i = int(start), int(end)
    return {
        "actual_id": actual.get("id"),
        "started_at": start_i,
        "ended_at": end_i,
        "billable": end_i > start_i,
        "reason": None if end_i > start_i else "STAGE_EMPTY_SPAN",
        "status": actual.get("status"),
        "start_event_id": actual.get("start_event_id"),
        "end_event_id": actual.get("end_event_id"),
        "transition_event_id": actual.get("transition_event_id"),
    }


def compute_ledger(state: dict[str, Any]) -> dict[str, Any]:
    """Recompute every family/period assessment from current evidence.

    Returns freshly built fragment dictionaries (not shared with the state
    document) plus per-family subsidy allocation traces and aggregation rows.
    """
    periods = sorted(
        state.get("billing_periods", {}).values(),
        key=lambda p: (int(p["start"]), int(p["end"]), str(p["id"])),
    )
    families = state.get("billing_families", {})
    students = state.get("billing_students", {})
    enrollments = state.get("billing_enrollments", {})
    price_book = state.get("billing_price_book", {})
    groups = state.get("billing_attendance", {})
    courses = state.get("courses", {})

    fragments: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    coverage: list[dict[str, Any]] = []

    for group_key, group in groups.items():
        student_id = str(group["student_id"])
        course_id = str(group["course_id"])
        phase_index = int(group["phase_index"])
        student = students.get(student_id)
        if student is None:
            skipped.append({"group_key": group_key, "reason": "STUDENT_MISSING",
                            "student_id": student_id})
            continue
        family_id = str(student["family_id"])
        enrollment = enrollments.get(enrollment_key(student_id, course_id))
        if enrollment is None:
            skipped.append({"group_key": group_key, "reason": "ENROLLMENT_MISSING",
                            "student_id": student_id, "course_id": course_id})
            continue
        # Settlement follows the enrollment effective at each minute: swap
        # campaigns materialize time-bounded enrollments (original class
        # until the switch minute, new class from the switch minute), so
        # presence only bills while the student actually holds a seat.
        seat_periods = enrollment_periods(enrollment)
        price = price_book.get(course_id)
        if price is None:
            skipped.append({"group_key": group_key, "reason": "PRICE_NOT_REGISTERED",
                            "course_id": course_id})
            continue
        stage = resolve_stage(state, course_id, phase_index)
        if stage is None:
            skipped.append({"group_key": group_key, "reason": "STAGE_NOT_STARTED",
                            "course_id": course_id, "phase_index": phase_index})
            continue
        if not stage["billable"]:
            skipped.append({"group_key": group_key, "reason": stage.get("reason") or "STAGE_NOT_BILLABLE",
                            "course_id": course_id, "phase_index": phase_index,
                            "stage": stage})
            continue

        union = merge_intervals(group.get("intervals") or [])
        clipped: list[tuple[int, int]] = []
        for segment in union:
            low = max(segment["start"], int(stage["started_at"]))
            high = min(segment["end"], int(stage["ended_at"]))
            for seat in seat_periods:
                seat_from = seat["valid_from_minute"]
                seat_until = seat["valid_until_minute"]
                piece_low = low if seat_from is None else max(low, int(seat_from))
                piece_high = high if seat_until is None else min(high, int(seat_until))
                if piece_high > piece_low:
                    clipped.append((piece_low, piece_high))

        clipped_minutes = sum(high - low for low, high in clipped)
        billed_minutes = 0
        for low, high in clipped:
            for period in periods:
                piece_start = max(low, int(period["start"]))
                piece_end = min(high, int(period["end"]))
                if piece_end <= piece_start:
                    continue
                minutes = piece_end - piece_start
                billed_minutes += minutes
                unit_price = int(price["unit_price_cents"])
                gross = minutes * unit_price
                course_eligible = as_bool(price.get("subsidy_eligible"),
                                          "price.subsidy_eligible", default=False)
                enrollment_eligible = as_bool(
                    enrollment.get("subsidy_eligible"),
                    "enrollment.subsidy_eligible", default=True)
                qualified = course_eligible and enrollment_eligible
                course = courses.get(course_id, {})
                fragments.append({
                    "fragment_key": (
                        f"FRAG:{family_id}:{student_id}:{course_id}:{phase_index}"
                        f":{piece_start}:{piece_end}"
                    ),
                    "family_id": family_id,
                    "student_id": student_id,
                    "student_name": student.get("name", student_id),
                    "course_id": course_id,
                    "course_name": course.get("name", course_id),
                    "phase_index": phase_index,
                    "period_id": str(period["id"]),
                    "start": piece_start,
                    "end": piece_end,
                    "minutes": minutes,
                    "unit_price_cents": unit_price,
                    "gross_cents": gross,
                    "subsidy_eligible": qualified,
                    "subsidy_cents": 0,
                    "net_cents": gross,
                    "group_key": group_key,
                    "group_revision": int(group.get("revision", 1)),
                    "actual_id": stage.get("actual_id"),
                    "stage_start": int(stage["started_at"]),
                    "stage_end": int(stage["ended_at"]),
                })
        coverage.append({
            "group_key": group_key,
            "family_id": family_id,
            "student_id": student_id,
            "course_id": course_id,
            "phase_index": phase_index,
            "union_intervals": union,
            "stage_start": stage["started_at"],
            "stage_end": stage["ended_at"],
            "enrollment_validity_periods": copy.deepcopy(seat_periods),
            "clipped_minutes": clipped_minutes,
            "billed_minutes": billed_minutes,
            "outside_period_minutes": clipped_minutes - billed_minutes,
        })
        if not clipped:
            skipped.append({"group_key": group_key, "reason": "NO_PRESENCE_INTERSECTION",
                            "course_id": course_id, "phase_index": phase_index,
                            "stage": {"started_at": stage["started_at"],
                                      "ended_at": stage["ended_at"]},
                            "union_intervals": union})

    # ---- Family-global subsidy allocation ---------------------------------
    family_ledgers: dict[str, Any] = {}
    for family_id, family in families.items():
        family_fragments = [f for f in fragments if f["family_id"] == family_id]
        qualified = [f for f in family_fragments if f["subsidy_eligible"]]
        qualified.sort(key=lambda f: (
            int(f["start"]),
            str(f["course_id"]),
            int(f["phase_index"]),
            str(f["student_id"]),
        ))
        remaining = normalize_cents(family.get("subsidy_cents", 0),
                                   "family.subsidy_cents", minimum=0)
        trace: list[dict[str, Any]] = []
        for rank, fragment in enumerate(qualified, start=1):
            before = remaining
            allocated = min(remaining, int(fragment["gross_cents"]))
            fragment["subsidy_cents"] = allocated
            fragment["net_cents"] = int(fragment["gross_cents"]) - allocated
            remaining -= allocated
            trace.append({
                "rank": rank,
                "fragment_key": fragment["fragment_key"],
                "period_id": fragment["period_id"],
                "start": fragment["start"],
                "end": fragment["end"],
                "course_id": fragment["course_id"],
                "phase_index": fragment["phase_index"],
                "student_id": fragment["student_id"],
                "minutes": fragment["minutes"],
                "gross_cents": fragment["gross_cents"],
                "subsidy_remaining_before_cents": before,
                "subsidy_allocated_cents": allocated,
                "subsidy_remaining_after_cents": remaining,
            })
        for fragment in family_fragments:
            if not fragment["subsidy_eligible"]:
                fragment["subsidy_cents"] = 0
                fragment["net_cents"] = int(fragment["gross_cents"])

        rows: dict[str, dict[str, Any]] = {}
        for period in periods:
            period_fragments = sorted(
                [f for f in family_fragments if f["period_id"] == str(period["id"])],
                key=lambda f: (int(f["start"]), str(f["course_id"]),
                               int(f["phase_index"]), str(f["student_id"])),
            )
            rows[str(period["id"])] = {
                "family_id": family_id,
                "period_id": str(period["id"]),
                "period_name": period.get("name", str(period["id"])),
                "period_start": int(period["start"]),
                "period_end": int(period["end"]),
                "minutes": sum(int(f["minutes"]) for f in period_fragments),
                "fragment_count": len(period_fragments),
                "gross_cents": sum(int(f["gross_cents"]) for f in period_fragments),
                "subsidy_cents": sum(int(f["subsidy_cents"]) for f in period_fragments),
                "net_cents": sum(int(f["net_cents"]) for f in period_fragments),
                "fragments": period_fragments,
            }
        family_ledgers[family_id] = {
            "family": copy.deepcopy(family),
            "subsidy_cents": normalize_cents(family.get("subsidy_cents", 0),
                                             "family.subsidy_cents", minimum=0),
            "subsidy_remaining_cents": remaining,
            "allocation_trace": trace,
            "rows": rows,
        }

    return {
        "periods": copy.deepcopy(periods),
        "families": family_ledgers,
        "fragments": fragments,
        "skipped": skipped,
        "coverage": coverage,
    }


def payment_summary(state: dict[str, Any], family_id: str,
                    period_id: str) -> dict[str, Any]:
    receipts: list[dict[str, Any]] = []
    refunds: list[dict[str, Any]] = []
    for payment in state.get("billing_payments", {}).values():
        if payment.get("family_id") != family_id or payment.get("period_id") != period_id:
            continue
        if payment.get("kind") == "refund":
            refunds.append(copy.deepcopy(payment))
        else:
            receipts.append(copy.deepcopy(payment))
    receipt_cents = sum(int(p["amount_cents"]) for p in receipts)
    refund_cents = sum(int(p["amount_cents"]) for p in refunds)
    return {
        "receipt_count": len(receipts),
        "refund_count": len(refunds),
        "receipt_cents": receipt_cents,
        "refund_cents": refund_cents,
        "net_received_cents": receipt_cents - refund_cents,
        "receipts": sorted(receipts, key=lambda p: int(p.get("seq", 0))),
        "refunds": sorted(refunds, key=lambda p: int(p.get("seq", 0))),
    }


# ---------------------------------------------------------------------------
# Service mixin: every method mutating state runs under the Service RLock.
# ---------------------------------------------------------------------------

class BillingMixin:
    # The concrete Service provides: state, lock, new_id, now_minute,
    # _write_unlocked.  The methods below only use those.

    # ------------------------------------------------------------- overview

    def billing_overview(self) -> dict[str, Any]:
        with self.lock:
            return {
                "ok": True,
                "schema_version": BILLING_SCHEMA_VERSION,
                "now_minute": self.now_minute(),
                "counts": {
                    "periods": len(self.state["billing_periods"]),
                    "families": len(self.state["billing_families"]),
                    "students": len(self.state["billing_students"]),
                    "enrollments": len(self.state["billing_enrollments"]),
                    "price_entries": len(self.state["billing_price_book"]),
                    "attendance_groups": len(self.state["billing_attendance"]),
                    "bills": len(self.state["billing_bills"]),
                    "payments": len(self.state["billing_payments"]),
                    "events": len(self.state["billing_events"]),
                },
                "endpoints": [
                    "GET/POST /api/billing/periods",
                    "GET/POST /api/billing/families",
                    "GET/POST /api/billing/students",
                    "GET/POST /api/billing/enrollments",
                    "GET/POST /api/billing/price-book",
                    "GET/POST /api/billing/attendance",
                    "GET  /api/billing/assessment",
                    "GET  /api/billing/ledger",
                    "GET/POST /api/billing/bills",
                    "POST /api/billing/bills/issue",
                    "GET  /api/billing/bills/{bill_id}",
                    "GET  /api/billing/bills/{bill_id}/reconciliation",
                    "GET/POST /api/billing/payments",
                    "POST /api/billing/receipts",
                    "POST /api/billing/refunds",
                    "GET  /api/billing/events",
                ],
            }

    def _billing_event_locked(self, kind: str, request_id: str,
                              **detail: Any) -> dict[str, Any]:
        event = {
            "id": self.new_id("BEVT"),
            "seq": int(self.state.get("seq", 0)),
            "kind": kind,
            "at_minute": self.now_minute(),
            "wall_time": time.time(),
            "request_id": request_id,
            **detail,
        }
        self.state["billing_events"].append(event)
        return event

    # ------------------------------------------------------------- periods

    def billing_list_periods(self) -> dict[str, Any]:
        with self.lock:
            periods = sorted(self.state["billing_periods"].values(),
                             key=lambda p: (int(p["start"]), int(p["end"]), str(p["id"])))
            return {"ok": True, "periods": copy.deepcopy(periods)}

    def billing_create_period(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            period_id = str(payload.get("id", payload.get("period_id")) or self.new_id("PER"))
            if period_id in self.state["billing_periods"]:
                raise Conflict("PERIOD_EXISTS", f"billing period {period_id} already exists")
            start = parse_minute(payload.get("start", payload.get("start_minute")),
                                 "start", minimum=-10**12)
            end = parse_minute(payload.get("end", payload.get("end_minute")),
                               "end", minimum=-10**12)
            if end <= start:
                raise BadRequest("period end must be strictly after start (half-open [start, end))")
            for other in self.state["billing_periods"].values():
                if start < int(other["end"]) and end > int(other["start"]):
                    raise Conflict(
                        "PERIOD_OVERLAPS",
                        f"period {period_id} [{start},{end}) overlaps "
                        f"period {other['id']} [{other['start']},{other['end']})",
                        {"new": {"start": start, "end": end},
                         "existing": {"id": other["id"],
                                      "start": int(other["start"]),
                                      "end": int(other["end"])}},
                    )
            period = {
                "id": period_id,
                "name": str(payload.get("name") or period_id),
                "start": start,
                "end": end,
                "note": payload.get("note", ""),
                "created_at_minute": self.now_minute(),
                "request_id": request_id,
            }
            self.state["billing_periods"][period_id] = period
            self._billing_event_locked("billing_period_created", request_id,
                                       period_id=period_id,
                                       interval={"start": start, "end": end})
            self._write_unlocked()
            return {"ok": True, "period": copy.deepcopy(period)}

    # ------------------------------------------------------------- families

    def billing_list_families(self) -> dict[str, Any]:
        with self.lock:
            families = sorted(self.state["billing_families"].values(),
                              key=lambda f: (str(f["id"])))
            return {"ok": True, "families": copy.deepcopy(families)}

    def billing_create_family(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            family_id = str(payload.get("id", payload.get("family_id")) or self.new_id("FAM"))
            if family_id in self.state["billing_families"]:
                raise Conflict("FAMILY_EXISTS", f"family {family_id} already exists")
            subsidy = normalize_cents(
                payload.get("subsidy_cents", payload.get("subsidy_amount_cents",
                                                          payload.get("subsidy"))),
                "subsidy_cents", minimum=0)
            family = {
                "id": family_id,
                "name": str(payload.get("name") or family_id),
                "subsidy_cents": subsidy,
                "note": payload.get("note", ""),
                "created_at_minute": self.now_minute(),
                "request_id": request_id,
            }
            self.state["billing_families"][family_id] = family
            self._billing_event_locked("family_registered", request_id,
                                       family_id=family_id, subsidy_cents=subsidy)
            self._write_unlocked()
            return {"ok": True, "family": copy.deepcopy(family)}

    def billing_get_family(self, family_id: str) -> dict[str, Any]:
        with self.lock:
            family = self.state["billing_families"].get(str(family_id))
            if family is None:
                raise NotFound("family", family_id)
            ledger = compute_ledger(self.state)
            section = self._family_assessment_locked(ledger, str(family_id))
            bills = [self._bill_summary_locked(bill)
                     for bill in sorted(self.state["billing_bills"].values(),
                                        key=lambda b: int(b.get("seq", 0)))
                     if bill.get("family_id") == str(family_id)]
            payments = [copy.deepcopy(p)
                        for p in sorted(self.state["billing_payments"].values(),
                                        key=lambda p: int(p.get("seq", 0)))
                        if p.get("family_id") == str(family_id)]
            return {
                "ok": True,
                "family": copy.deepcopy(family),
                "assessment": section,
                "bills": bills,
                "payments": payments,
            }

    # ------------------------------------------------------------- students

    def billing_list_students(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        family_id = query.get("family_id")
        with self.lock:
            students = list(self.state["billing_students"].values())
            if family_id:
                students = [s for s in students if s.get("family_id") == str(family_id)]
            students.sort(key=lambda s: (str(s.get("family_id")), str(s["id"])))
            return {"ok": True, "students": copy.deepcopy(students)}

    def billing_create_student(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            student_id = str(payload.get("id", payload.get("student_id")) or self.new_id("STU"))
            if student_id in self.state["billing_students"]:
                raise Conflict("STUDENT_EXISTS", f"student {student_id} already exists")
            family_id = str(payload.get("family_id") or "")
            if not family_id or family_id not in self.state["billing_families"]:
                raise NotFound("family", family_id or "<missing>")
            student = {
                "id": student_id,
                "name": str(payload.get("name") or student_id),
                "family_id": family_id,
                "note": payload.get("note", ""),
                "created_at_minute": self.now_minute(),
                "request_id": request_id,
            }
            self.state["billing_students"][student_id] = student
            self._billing_event_locked("student_registered", request_id,
                                       student_id=student_id, family_id=family_id)
            self._write_unlocked()
            return {"ok": True, "student": copy.deepcopy(student)}

    # ------------------------------------------------------------ enrollments

    def _swap_check_enrollment_locked(self, student_id: str,
                                      course_id: str) -> None:
        """Hook point for the swap subsystem (see swap.py).

        The base billing books place no capacity limits on enrollment; the
        SwapMixin overrides this to enforce participating-class capacities
        and the one-seat-per-student rule while a swap campaign is open.
        """
        return None

    def billing_list_enrollments(self) -> dict[str, Any]:
        with self.lock:
            enrollments = sorted(self.state["billing_enrollments"].values(),
                                 key=lambda e: (str(e.get("student_id")),
                                                str(e.get("course_id"))))
            return {"ok": True, "enrollments": copy.deepcopy(enrollments)}

    def billing_create_enrollment(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            student_id = str(payload.get("student_id") or "")
            course_id = str(payload.get("course_id") or "")
            if not student_id or student_id not in self.state["billing_students"]:
                raise NotFound("student", student_id or "<missing>")
            if not course_id or course_id not in self.state["courses"]:
                raise NotFound("course", course_id or "<missing>")
            key = enrollment_key(student_id, course_id)
            if key in self.state["billing_enrollments"]:
                raise Conflict("ENROLLMENT_EXISTS",
                               f"student {student_id} is already enrolled in course {course_id}",
                               {"enrollment_key": key})
            # An open swap campaign constrains ordinary enrollment into its
            # participating classes (capacity + one seat per student).
            self._swap_check_enrollment_locked(student_id, course_id)
            enrollment = {
                "key": key,
                "student_id": student_id,
                "course_id": course_id,
                "subsidy_eligible": as_bool(payload.get("subsidy_eligible"),
                                             "subsidy_eligible", default=True),
                "enrolled_at_minute": self.now_minute(
                    payload.get("enrolled_at_minute", payload.get("at_minute"))),
                "valid_from_minute": None,
                "valid_until_minute": None,
                "note": payload.get("note", ""),
                "request_id": request_id,
            }
            self.state["billing_enrollments"][key] = enrollment
            self._billing_event_locked("enrollment_registered", request_id,
                                       enrollment_key=key,
                                       student_id=student_id, course_id=course_id)
            self._write_unlocked()
            return {"ok": True, "enrollment": copy.deepcopy(enrollment)}

    # ------------------------------------------------------------- price book

    def billing_list_price_book(self) -> dict[str, Any]:
        with self.lock:
            entries = sorted(self.state["billing_price_book"].values(),
                             key=lambda p: str(p["course_id"]))
            changes = [c for c in self.state.get("billing_price_changes", [])]
            return {"ok": True, "price_book": copy.deepcopy(entries),
                    "price_changes": copy.deepcopy(changes)}

    def billing_upsert_price(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            course_id = str(payload.get("course_id") or payload.get("course") or "")
            if not course_id or course_id not in self.state["courses"]:
                raise NotFound("course", course_id or "<missing>")
            unit_price = normalize_cents(
                payload.get("unit_price_cents",
                            payload.get("price_per_minute_cents",
                                        payload.get("unit_price", payload.get("price")))),
                "unit_price_cents", minimum=1)
            eligible = as_bool(payload.get("subsidy_eligible",
                                           payload.get("subsidy_allowed")),
                               "subsidy_eligible", default=False)
            existing = self.state["billing_price_book"].get(course_id)
            version = int(existing.get("version", 0)) + 1 if existing else 1
            entry = {
                "course_id": course_id,
                "course_name": self.state["courses"][course_id].get("name", course_id),
                "unit_price_cents": unit_price,
                "subsidy_eligible": eligible,
                "version": version,
                "updated_at_minute": self.now_minute(),
                "request_id": request_id,
            }
            self.state["billing_price_book"][course_id] = entry
            change = {
                "id": self.new_id("PRC"),
                "seq": int(self.state.get("seq", 0)),
                "course_id": course_id,
                "version": version,
                "unit_price_cents": unit_price,
                "subsidy_eligible": eligible,
                "previous": None if existing is None else {
                    "unit_price_cents": int(existing["unit_price_cents"]),
                    "subsidy_eligible": bool(existing.get("subsidy_eligible")),
                    "version": int(existing.get("version", 0)),
                },
                "at_minute": self.now_minute(),
                "request_id": request_id,
                "note": payload.get("note", ""),
            }
            self.state.setdefault("billing_price_changes", []).append(change)
            self._billing_event_locked("course_price_registered", request_id,
                                       course_id=course_id, version=version,
                                       unit_price_cents=unit_price,
                                       subsidy_eligible=eligible)
            self._write_unlocked()
            return {"ok": True, "price_entry": copy.deepcopy(entry),
                    "price_change": copy.deepcopy(change)}

    # ------------------------------------------------------------ attendance

    def billing_list_attendance(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        student_id = query.get("student_id")
        course_id = query.get("course_id")
        phase_index = query.get("phase_index")
        with self.lock:
            groups = list(self.state["billing_attendance"].values())
            if student_id:
                groups = [g for g in groups if g.get("student_id") == str(student_id)]
            if course_id:
                groups = [g for g in groups if g.get("course_id") == str(course_id)]
            if phase_index is not None and phase_index != "":
                wanted = parse_int(phase_index, "phase_index", minimum=0)
                groups = [g for g in groups if int(g.get("phase_index", -1)) == wanted]
            groups.sort(key=lambda g: (str(g.get("student_id")), str(g.get("course_id")),
                                       int(g.get("phase_index", 0))))
            enriched = []
            for group in groups:
                item = copy.deepcopy(group)
                item["stage"] = resolve_stage(self.state, str(group["course_id"]),
                                              int(group["phase_index"]))
                item["union_intervals"] = merge_intervals(group.get("intervals") or [])
                enriched.append(item)
            return {"ok": True, "attendance_groups": enriched}

    def billing_upsert_attendance(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            student_id = str(payload.get("student_id") or "")
            course_id = str(payload.get("course_id") or "")
            phase_index = parse_int(payload.get("phase_index", 0), "phase_index", minimum=0)
            if not student_id or student_id not in self.state["billing_students"]:
                raise NotFound("student", student_id or "<missing>")
            if not course_id or course_id not in self.state["courses"]:
                raise NotFound("course", course_id or "<missing>")
            course = self.state["courses"][course_id]
            phases = course.get("phases") or []
            if phase_index >= len(phases):
                raise BadRequest(
                    f"phase_index {phase_index} is outside course {course_id} "
                    f"({len(phases)} phases)")
            if enrollment_key(student_id, course_id) not in self.state["billing_enrollments"]:
                raise Conflict("ENROLLMENT_MISSING",
                               f"student {student_id} is not enrolled in course {course_id}; "
                               "register the enrollment before attendance")
            if course_id not in self.state["billing_price_book"]:
                raise Conflict("PRICE_BOOK_MISSING",
                               f"course {course_id} has no fixed per-minute price; "
                               "register its price before attendance")

            intervals = normalize_intervals(
                payload.get("intervals", payload.get("presence_intervals",
                                                     payload.get("segments"))),
                "intervals")
            key = attendance_key(student_id, course_id, phase_index)
            existing = self.state["billing_attendance"].get(key)
            now = self.now_minute(payload.get("at_minute", payload.get("reported_at")))
            revision = int(existing["revision"]) + 1 if existing else 1
            history_entry = {
                "revision": revision,
                "intervals": copy.deepcopy(intervals),
                "at_minute": now,
                "request_id": request_id,
                "station_id": str(payload.get("station_id", "teacher")),
                "note": payload.get("note", ""),
            }
            group = {
                "key": key,
                "student_id": student_id,
                "student_name": self.state["billing_students"][student_id].get("name"),
                "course_id": course_id,
                "course_name": course.get("name", course_id),
                "phase_index": phase_index,
                "intervals": intervals,
                "union_intervals": merge_intervals(intervals),
                "revision": revision,
                "status": "withdrawn" if not intervals else "active",
                "created_at_minute": int(existing["created_at_minute"]) if existing else now,
                "updated_at_minute": now,
                "station_id": str(payload.get("station_id", "teacher")),
                "operator_id": payload.get("operator_id"),
                "note": payload.get("note", ""),
                "last_request_id": request_id,
                "history": (list(existing.get("history", [])) if existing else [])
                           + [history_entry],
            }
            self.state["billing_attendance"][key] = group
            self._billing_event_locked(
                "attendance_group_updated" if existing else "attendance_group_registered",
                request_id, group_key=key, revision=revision,
                family_id=str(self.state["billing_students"][student_id]["family_id"]),
                student_id=student_id, course_id=course_id, phase_index=phase_index,
                interval_count=len(intervals), withdrawn=not intervals)

            ledger = compute_ledger(self.state)
            current_fragments = [copy.deepcopy(f) for f in ledger["fragments"]
                                 if f["group_key"] == key]
            self._write_unlocked()
            return {
                "ok": True,
                "group": copy.deepcopy(group),
                "revision": revision,
                "withdrawn": not intervals,
                "stage": resolve_stage(self.state, course_id, phase_index),
                "current_fragments": current_fragments,
                "skipped": [s for s in ledger["skipped"] if s.get("group_key") == key],
            }

    # ------------------------------------------------------------ assessment

    def _family_assessment_locked(self, ledger: dict[str, Any], family_id: str,
                                  period_id: str | None = None) -> dict[str, Any]:
        entry = ledger["families"].get(family_id)
        if entry is None:
            # Family exists in the billing books but has no fragments yet.
            family = self.state["billing_families"].get(family_id, {"id": family_id})
            entry = {
                "family": copy.deepcopy(family),
                "subsidy_cents": int(family.get("subsidy_cents", 0)),
                "subsidy_remaining_cents": int(family.get("subsidy_cents", 0)),
                "allocation_trace": [],
                "rows": {},
            }
        rows_out: list[dict[str, Any]] = []
        for period in ledger["periods"]:
            pid = str(period["id"])
            if period_id is not None and pid != str(period_id):
                continue
            row = entry["rows"].get(pid)
            if row is None:
                row = {
                    "family_id": family_id, "period_id": pid,
                    "period_name": period.get("name", pid),
                    "period_start": int(period["start"]),
                    "period_end": int(period["end"]),
                    "minutes": 0, "fragment_count": 0,
                    "gross_cents": 0, "subsidy_cents": 0, "net_cents": 0,
                    "fragments": [],
                }
            payments = payment_summary(self.state, family_id, pid)
            row_out = copy.deepcopy(row)
            row_out["payments"] = {
                k: v for k, v in payments.items() if k not in {"receipts", "refunds"}
            }
            row_out["balance_cents"] = (
                int(row_out["net_cents"]) - int(payments["net_received_cents"]))
            rows_out.append(row_out)
        return {
            "family": entry["family"],
            "subsidy_cents": entry["subsidy_cents"],
            "subsidy_remaining_cents": entry["subsidy_remaining_cents"],
            "allocation_trace": copy.deepcopy(entry["allocation_trace"]),
            "periods": rows_out,
        }

    def billing_assessment(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        family_id = query.get("family_id")
        period_id = query.get("period_id")
        with self.lock:
            if family_id and family_id not in self.state["billing_families"]:
                raise NotFound("family", family_id)
            if period_id and period_id not in self.state["billing_periods"]:
                raise NotFound("billing period", period_id)
            ledger = compute_ledger(self.state)
            family_ids = [str(family_id)] if family_id else sorted(
                self.state["billing_families"].keys())
            families_out = [
                self._family_assessment_locked(ledger, fid, period_id)
                for fid in family_ids
            ]
            return {
                "ok": True,
                "now_minute": self.now_minute(),
                "periods": copy.deepcopy(ledger["periods"]),
                "families": families_out,
                "evidence_skipped": copy.deepcopy(ledger["skipped"]),
                "coverage": copy.deepcopy(ledger["coverage"]),
            }

    def billing_ledger(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        family_id = query.get("family_id")
        period_id = query.get("period_id")
        if not family_id or not period_id:
            raise BadRequest("ledger requires family_id and period_id")
        with self.lock:
            if family_id not in self.state["billing_families"]:
                raise NotFound("family", family_id)
            if period_id not in self.state["billing_periods"]:
                raise NotFound("billing period", period_id)
            bill = bill_for_family_period(self.state, family_id, period_id)
            ledger = compute_ledger(self.state)
            section = self._family_assessment_locked(ledger, family_id, period_id)
            row = section["periods"][0] if section["periods"] else None
            payments = payment_summary(self.state, family_id, period_id)
            result: dict[str, Any] = {
                "ok": True,
                "family": copy.deepcopy(self.state["billing_families"][family_id]),
                "period": copy.deepcopy(self.state["billing_periods"][period_id]),
                "bill": copy.deepcopy(bill) if bill else None,
                "current": row,
                "payments": copy.deepcopy(payments),
                "balance_cents": (int(row["net_cents"]) if row else 0)
                                 - int(payments["net_received_cents"]),
            }
            if bill is not None:
                result["reconciliation"] = self._reconciliation_locked(bill, ledger)
            return result

    # ---------------------------------------------------------------- bills

    def _bill_summary_locked(self, bill: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": bill["id"],
            "family_id": bill["family_id"],
            "family_name": bill.get("family_name"),
            "period_id": bill["period_id"],
            "period_name": bill.get("period_name"),
            "issued_at_minute": bill.get("issued_at_minute"),
            "request_id": bill.get("request_id"),
            "status": bill.get("status", "issued"),
            "totals": copy.deepcopy(bill.get("totals", {})),
        }

    def billing_list_bills(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        family_id = query.get("family_id")
        period_id = query.get("period_id")
        with self.lock:
            bills = list(self.state["billing_bills"].values())
            if family_id:
                bills = [b for b in bills if b.get("family_id") == str(family_id)]
            if period_id:
                bills = [b for b in bills if b.get("period_id") == str(period_id)]
            bills.sort(key=lambda b: int(b.get("seq", 0)))
            return {"ok": True, "bills": [self._bill_summary_locked(b) for b in bills]}

    def billing_issue_bill(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            family_id = str(payload.get("family_id") or "")
            period_id = str(payload.get("period_id") or "")
            family = self.state["billing_families"].get(family_id)
            if family is None:
                raise NotFound("family", family_id or "<missing>")
            period = self.state["billing_periods"].get(period_id)
            if period is None:
                raise NotFound("billing period", period_id or "<missing>")

            now = self.now_minute(payload.get("issued_at_minute"))
            period_end = int(period["end"])
            if now < period_end:
                raise Conflict(
                    "PERIOD_NOT_CLOSED",
                    f"period {period_id} ends at minute {period_end} but current "
                    f"business minute is {now}; bills may only be issued after the period ends",
                    {"period_id": period_id, "period_end": period_end,
                     "now_minute": now, "remaining_minutes": period_end - now},
                )

            existing = bill_for_family_period(self.state, family_id, period_id)
            if existing is not None:
                raise Conflict(
                    "BILL_ALREADY_ISSUED",
                    f"an original bill {existing['id']} already exists for family "
                    f"{family_id} and period {period_id}; corrections are tracked via "
                    "reconciliation instead of re-issuing",
                    {"bill_id": existing["id"]},
                )

            bill_id = str(payload.get("id") or self.new_id("BILL"))
            if bill_id in self.state["billing_bills"]:
                raise Conflict("BILL_EXISTS", f"bill {bill_id} already exists")

            ledger = compute_ledger(self.state)
            family_ledger = ledger["families"].get(family_id)
            row = (family_ledger["rows"].get(period_id)
                   if family_ledger else None)
            if row is None:
                raise RuntimeError(f"internal: missing assessment row for {family_id}/{period_id}")

            # Evidence snapshot for the fragments counted on THIS bill.
            group_keys = sorted({str(f["group_key"]) for f in row["fragments"]})
            evidence: list[dict[str, Any]] = []
            evidence_revisions: dict[str, int] = {}
            stage_fingerprints: dict[str, Any] = {}
            for group_key in group_keys:
                group = self.state["billing_attendance"][group_key]
                stage = resolve_stage(self.state, str(group["course_id"]),
                                      int(group["phase_index"]))
                enrollment = self.state["billing_enrollments"].get(
                    enrollment_key(str(group["student_id"]), str(group["course_id"])))
                evidence.append({
                    "group_key": group_key,
                    "student_id": group["student_id"],
                    "course_id": group["course_id"],
                    "phase_index": int(group["phase_index"]),
                    "revision": int(group["revision"]),
                    "submitted_intervals": copy.deepcopy(group.get("intervals", [])),
                    "union_intervals": copy.deepcopy(
                        merge_intervals(group.get("intervals") or [])),
                    "stage": copy.deepcopy(stage),
                    "enrollment": {
                        "validity_periods": copy.deepcopy(
                            enrollment_periods(enrollment)),
                        "subsidy_eligible": bool(enrollment.get("subsidy_eligible", True)),
                        "swap": copy.deepcopy(enrollment.get("swap")),
                    } if enrollment is not None else None,
                    "station_id": group.get("station_id"),
                    "last_request_id": group.get("last_request_id"),
                })
                evidence_revisions[group_key] = int(group["revision"])
                if stage is not None:
                    stage_fingerprints[group_key] = {
                        "actual_id": stage.get("actual_id"),
                        "started_at": stage.get("started_at"),
                        "ended_at": stage.get("ended_at"),
                    }

            # Family-wide evidence fingerprints at issue time, so a later
            # correction in an EARLIER period shows up on this bill's
            # reconciliation through subsidy reallocation.
            family_student_ids = {
                str(s["id"]) for s in self.state["billing_students"].values()
                if s.get("family_id") == family_id
            }
            family_group_revisions: dict[str, int] = {}
            family_stage_fingerprints: dict[str, Any] = {}
            for group in self.state["billing_attendance"].values():
                if str(group.get("student_id")) not in family_student_ids:
                    continue
                gkey = str(group["key"])
                family_group_revisions[gkey] = int(group["revision"])
                stage = resolve_stage(self.state, str(group["course_id"]),
                                      int(group["phase_index"]))
                family_stage_fingerprints[gkey] = (
                    copy.deepcopy(stage) if stage is not None else None)

            enrolled_course_ids = {
                str(e["course_id"]) for e in self.state["billing_enrollments"].values()
                if str(e["student_id"]) in family_student_ids
            }
            family_price_snapshot = {
                cid: copy.deepcopy(price)
                for cid, price in self.state["billing_price_book"].items()
                if cid in enrolled_course_ids
            }

            bill = {
                "id": bill_id,
                "seq": self.state["seq"] + 1,
                "schema_version": BILLING_SCHEMA_VERSION,
                "kind": "family_period_original_bill",
                "status": "issued",
                "family_id": family_id,
                "family_name": family.get("name", family_id),
                "period_id": period_id,
                "period_name": period.get("name", period_id),
                "period_start": int(period["start"]),
                "period_end": int(period["end"]),
                "issued_at_minute": now,
                "issued_wall_time": time.time(),
                "station_id": str(payload.get("station_id", "finance")),
                "operator_id": payload.get("operator_id"),
                "request_id": request_id,
                "note": payload.get("note", ""),
                "family_subsidy_cents": int(family.get("subsidy_cents", 0)),
                "totals": {
                    "minutes": int(row["minutes"]),
                    "fragment_count": int(row["fragment_count"]),
                    "gross_cents": int(row["gross_cents"]),
                    "subsidy_cents": int(row["subsidy_cents"]),
                    "net_cents": int(row["net_cents"]),
                },
                "fragments": copy.deepcopy(row["fragments"]),
                "subsidy_allocation": copy.deepcopy(family_ledger["allocation_trace"]),
                "evidence": evidence,
                "evidence_revisions": evidence_revisions,
                "stage_fingerprints": stage_fingerprints,
                "family_group_revisions": family_group_revisions,
                "family_stage_fingerprints": family_stage_fingerprints,
                "family_price_snapshot": family_price_snapshot,
            }
            # seq is assigned via next_seq so event/ordering counters agree.
            bill["seq"] = self.next_seq()
            self.state["billing_bills"][bill_id] = bill
            self._billing_event_locked(
                "bill_issued", request_id, bill_id=bill_id,
                family_id=family_id, period_id=period_id,
                totals=copy.deepcopy(bill["totals"]))
            self._write_unlocked()
            return {"ok": True, "bill": copy.deepcopy(bill)}

    def billing_get_bill(self, bill_id: str) -> dict[str, Any]:
        with self.lock:
            bill = self.state["billing_bills"].get(str(bill_id))
            if bill is None:
                raise NotFound("bill", bill_id)
            payments = payment_summary(self.state, bill["family_id"], bill["period_id"])
            balance = int(bill["totals"]["net_cents"]) - int(payments["net_received_cents"])
            return {
                "ok": True,
                "bill": copy.deepcopy(bill),
                "payments": copy.deepcopy(payments),
                "bill_balance_cents": balance,
                # Current reassessment for comparison; full diff is on the
                # reconciliation endpoint.
                "current": self._current_row_locked(bill["family_id"], bill["period_id"]),
            }

    def _current_row_locked(self, family_id: str, period_id: str) -> dict[str, Any]:
        ledger = compute_ledger(self.state)
        section = self._family_assessment_locked(ledger, family_id, period_id)
        return section["periods"][0] if section["periods"] else None

    def _diff_evidence_locked(self, bill: dict[str, Any],
                              ledger: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Compare a bill's evidence fingerprints with current state."""
        if ledger is None:
            ledger = compute_ledger(self.state)
        fragment_periods: dict[str, set[str]] = {}
        for fragment in ledger["fragments"]:
            fragment_periods.setdefault(str(fragment["group_key"]), set()).add(
                str(fragment["period_id"]))
        changes: list[dict[str, Any]] = []
        family_id = bill["family_id"]
        family_student_ids = {
            str(s["id"]) for s in self.state["billing_students"].values()
            if s.get("family_id") == family_id
        }
        snap_revisions = bill.get("family_group_revisions",
                                   bill.get("evidence_revisions", {}))
        snap_stages = bill.get("family_stage_fingerprints",
                               bill.get("stage_fingerprints", {}))
        current_groups = {
            str(g["key"]): g for g in self.state["billing_attendance"].values()
            if str(g.get("student_id")) in family_student_ids
        }
        for group_key, group in sorted(current_groups.items()):
            old_rev = snap_revisions.get(group_key)
            new_rev = int(group["revision"])
            old_stage = snap_stages.get(group_key)
            new_stage = resolve_stage(self.state, str(group["course_id"]),
                                     int(group["phase_index"]))
            period_ids = sorted(fragment_periods.get(group_key, set()))
            if old_rev is None:
                changes.append({
                    "kind": "attendance_added",
                    "group_key": group_key,
                    "student_id": group["student_id"],
                    "course_id": group["course_id"],
                    "phase_index": int(group["phase_index"]),
                    "period_ids": period_ids,
                    "bill_revision": None,
                    "current_revision": new_rev,
                    "current_intervals": copy.deepcopy(group.get("intervals", [])),
                    "current_union": copy.deepcopy(group.get("union_intervals", [])),
                })
                continue
            if new_rev != int(old_rev):
                kind = ("attendance_withdrawn"
                        if not group.get("intervals") else "attendance_corrected")
                old_evidence = next((e for e in bill.get("evidence", [])
                                     if e.get("group_key") == group_key), None)
                changes.append({
                    "kind": kind,
                    "group_key": group_key,
                    "student_id": group["student_id"],
                    "course_id": group["course_id"],
                    "phase_index": int(group["phase_index"]),
                    "period_ids": period_ids,
                    "bill_revision": int(old_rev),
                    "current_revision": new_rev,
                    "bill_intervals": (copy.deepcopy(old_evidence["submitted_intervals"])
                                       if old_evidence else None),
                    "current_intervals": copy.deepcopy(group.get("intervals", [])),
                    "bill_union": (copy.deepcopy(old_evidence["union_intervals"])
                                   if old_evidence else None),
                    "current_union": copy.deepcopy(
                        merge_intervals(group.get("intervals") or [])),
                    "last_request_id": group.get("last_request_id"),
                })
            if old_stage != new_stage:
                changes.append({
                    "kind": "stage_confirmation_changed",
                    "group_key": group_key,
                    "student_id": group["student_id"],
                    "course_id": group["course_id"],
                    "phase_index": int(group["phase_index"]),
                    "period_ids": period_ids,
                    "bill_stage": copy.deepcopy(old_stage),
                    "current_stage": copy.deepcopy(new_stage),
                })

        # Groups present at issue but later removed from the books (the API
        # never deletes groups today; kept for completeness).
        for group_key, old_rev in snap_revisions.items():
            if group_key not in current_groups:
                changes.append({
                    "kind": "attendance_removed",
                    "group_key": group_key,
                    "bill_revision": int(old_rev),
                    "current_revision": None,
                })

        # Price book changes for the family's enrolled courses.
        snap_prices = bill.get("family_price_snapshot", {})
        for course_id, current_price in self.state["billing_price_book"].items():
            if course_id not in snap_prices:
                continue
            old_price = snap_prices[course_id]
            if (int(old_price["unit_price_cents"]) != int(current_price["unit_price_cents"])
                    or as_bool(old_price.get("subsidy_eligible"), "old", False)
                    != as_bool(current_price.get("subsidy_eligible"), "new", False)):
                changes.append({
                    "kind": "price_changed",
                    "course_id": course_id,
                    "bill_price": copy.deepcopy(old_price),
                    "current_price": copy.deepcopy(current_price),
                })
        return changes

    def _reconciliation_locked(self, bill: dict[str, Any],
                               ledger: dict[str, Any] | None = None) -> dict[str, Any]:
        if ledger is None:
            ledger = compute_ledger(self.state)
        current = self._family_assessment_locked(
            ledger, bill["family_id"], bill["period_id"])["periods"][0]
        totals = bill["totals"]
        delta = {
            "minutes": int(current["minutes"]) - int(totals["minutes"]),
            "fragment_count": int(current["fragment_count"]) - int(totals["fragment_count"]),
            "gross_cents": int(current["gross_cents"]) - int(totals["gross_cents"]),
            "subsidy_cents": int(current["subsidy_cents"]) - int(totals["subsidy_cents"]),
            "net_cents": int(current["net_cents"]) - int(totals["net_cents"]),
        }
        payments = payment_summary(self.state, bill["family_id"], bill["period_id"])
        balance = int(current["net_cents"]) - int(payments["net_received_cents"])
        return {
            "bill_totals": copy.deepcopy(totals),
            "current_totals": {
                k: current[k] for k in
                ("minutes", "fragment_count", "gross_cents", "subsidy_cents", "net_cents")
            },
            "delta": delta,
            "changes": self._diff_evidence_locked(bill, ledger),
            "payments": copy.deepcopy(payments),
            "balance_cents": balance,
        }

    def billing_reconcile_bill(self, bill_id: str) -> dict[str, Any]:
        with self.lock:
            bill = self.state["billing_bills"].get(str(bill_id))
            if bill is None:
                raise NotFound("bill", bill_id)
            ledger = compute_ledger(self.state)
            reconciliation = self._reconciliation_locked(bill, ledger)
            return {
                "ok": True,
                "bill": copy.deepcopy(bill),
                "reconciliation": reconciliation,
            }

    # -------------------------------------------------------------- payments

    def billing_list_payments(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        family_id = query.get("family_id")
        period_id = query.get("period_id")
        kind = query.get("kind")
        source_payment_id = query.get("source_payment_id")
        with self.lock:
            payments = list(self.state["billing_payments"].values())
            if family_id:
                payments = [p for p in payments if p.get("family_id") == str(family_id)]
            if period_id:
                payments = [p for p in payments if p.get("period_id") == str(period_id)]
            if kind:
                payments = [p for p in payments if p.get("kind") == str(kind)]
            if source_payment_id:
                payments = [p for p in payments
                            if p.get("source_payment_id") == str(source_payment_id)]
            payments.sort(key=lambda p: int(p.get("seq", 0)))
            return {"ok": True, "payments": copy.deepcopy(payments)}

    def billing_register_receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        merged = dict(payload)
        merged.setdefault("kind", "receipt")
        return self.billing_register_payment(merged)

    def billing_register_refund(self, payload: dict[str, Any]) -> dict[str, Any]:
        merged = dict(payload)
        merged["kind"] = "refund"
        return self.billing_register_payment(merged)

    def billing_register_payment(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            kind = str(payload.get("kind", "receipt"))
            if kind not in {"receipt", "refund"}:
                raise BadRequest("payment kind must be 'receipt' or 'refund'")
            family_id = str(payload.get("family_id") or "")
            period_id = str(payload.get("period_id") or "")
            family = self.state["billing_families"].get(family_id)
            if family is None:
                raise NotFound("family", family_id or "<missing>")
            period = self.state["billing_periods"].get(period_id)
            if period is None:
                raise NotFound("billing period", period_id or "<missing>")
            bill = bill_for_family_period(self.state, family_id, period_id)
            if bill is None:
                raise Conflict(
                    "BILL_NOT_ISSUED",
                    "payments can only be registered against an issued original bill "
                    f"for family {family_id} / period {period_id}",
                    {"family_id": family_id, "period_id": period_id},
                )

            amount = normalize_cents(
                payload.get("amount_cents", payload.get("amount")),
                "amount_cents", minimum=1)
            at = self.now_minute(payload.get("at_minute", payload.get("paid_at",
                                                                      payload.get("refunded_at"))))

            ledger = compute_ledger(self.state)
            current = self._family_assessment_locked(ledger, family_id, period_id)
            row = current["periods"][0]
            assessed_net = int(row["net_cents"])
            totals = payment_summary(self.state, family_id, period_id)
            net_received = int(totals["net_received_cents"])
            balance = assessed_net - net_received

            source_payment: dict[str, Any] | None = None
            if kind == "receipt":
                if balance <= 0:
                    raise Conflict(
                        "NO_RECEIVABLE_BALANCE",
                        f"family {family_id} / period {period_id} has no positive "
                        f"receivable balance (current assessed net {assessed_net} fen, "
                        f"net received {net_received} fen)",
                        {"assessed_net_cents": assessed_net,
                         "net_received_cents": net_received,
                         "balance_cents": balance},
                    )
                if amount > balance:
                    raise Conflict(
                        "PAYMENT_EXCEEDS_RECEIVABLE",
                        f"receipt of {amount} fen exceeds the current receivable "
                        f"balance of {balance} fen",
                        {"amount_cents": amount, "balance_cents": balance,
                         "assessed_net_cents": assessed_net,
                         "net_received_cents": net_received},
                    )
            else:
                source_id = str(payload.get("source_payment_id",
                                            payload.get("receipt_id",
                                                        payload.get("refund_of", ""))) or "")
                if not source_id:
                    raise BadRequest("refund requires source_payment_id (the original receipt)")
                source_payment = self.state["billing_payments"].get(source_id)
                if (source_payment is None or source_payment.get("kind") != "receipt"
                        or source_payment.get("family_id") != family_id
                        or source_payment.get("period_id") != period_id):
                    raise NotFound(
                        "original receipt",
                        f"{source_id} (must be a receipt of family {family_id} / "
                        f"period {period_id})")
                already_refunded = sum(
                    int(p["amount_cents"]) for p in self.state["billing_payments"].values()
                    if p.get("kind") == "refund"
                    and p.get("source_payment_id") == source_id)
                source_amount = int(source_payment["amount_cents"])
                if already_refunded + amount > source_amount:
                    raise Conflict(
                        "REFUND_EXCEEDS_SOURCE_RECEIPT",
                        f"cumulative refunds against receipt {source_id} "
                        f"({already_refunded + amount} fen) exceed the original receipt "
                        f"({source_amount} fen); already refunded {already_refunded} fen",
                        {"source_payment_id": source_id, "source_amount_cents": source_amount,
                         "already_refunded_cents": already_refunded,
                         "requested_amount_cents": amount,
                         "remaining_refundable_against_source_cents":
                             source_amount - already_refunded},
                    )
                if balance >= 0:
                    raise Conflict(
                        "NO_REFUNDABLE_BALANCE",
                        f"family {family_id} / period {period_id} has no negative "
                        f"balance to refund (current balance {balance} fen)",
                        {"assessed_net_cents": assessed_net,
                         "net_received_cents": net_received,
                         "balance_cents": balance},
                    )
                refundable = -balance
                if amount > refundable:
                    raise Conflict(
                        "REFUND_EXCEEDS_REFUNDABLE",
                        f"refund of {amount} fen exceeds the current refundable "
                        f"balance of {refundable} fen",
                        {"amount_cents": amount, "refundable_cents": refundable,
                         "balance_cents": balance,
                         "assessed_net_cents": assessed_net,
                         "net_received_cents": net_received},
                    )

            payment_id = str(payload.get("id") or self.new_id(
                "RCP" if kind == "receipt" else "RFD"))
            if payment_id in self.state["billing_payments"]:
                raise Conflict("PAYMENT_EXISTS", f"payment {payment_id} already exists")
            payment = {
                "id": payment_id,
                "seq": self.next_seq(),
                "kind": kind,
                "family_id": family_id,
                "period_id": period_id,
                "bill_id": bill["id"],
                "amount_cents": amount,
                "at_minute": at,
                "wall_time": time.time(),
                "method": str(payload.get("method",
                                           "original_route" if kind == "refund" else "cash")),
                "station_id": str(payload.get("station_id", "finance")),
                "operator_id": payload.get("operator_id"),
                "note": payload.get("note", ""),
                "request_id": request_id,
                "source_payment_id": (source_payment["id"] if source_payment else None),
                "registered_balance_cents": balance,
                "registered_assessed_net_cents": assessed_net,
                "registered_net_received_cents": net_received,
            }
            self.state["billing_payments"][payment_id] = payment
            self._billing_event_locked(
                "payment_receipt_registered" if kind == "receipt"
                else "payment_refund_registered",
                request_id, payment_id=payment_id, payment_kind=kind,
                family_id=family_id, period_id=period_id, amount_cents=amount,
                source_payment_id=payment["source_payment_id"],
                balance_before_cents=balance)
            self._write_unlocked()

            fresh = payment_summary(self.state, family_id, period_id)
            new_balance = assessed_net - int(fresh["net_received_cents"])
            return {
                "ok": True,
                "payment": copy.deepcopy(payment),
                "payment_summary": {k: v for k, v in fresh.items()
                                     if k not in {"receipts", "refunds"}},
                "ledger": {
                    "family_id": family_id,
                    "period_id": period_id,
                    "bill_id": bill["id"],
                    "assessed_net_cents": assessed_net,
                    "net_received_cents": int(fresh["net_received_cents"]),
                    "balance_cents": new_balance,
                    "state": "receivable" if new_balance > 0
                    else ("refundable" if new_balance < 0 else "settled"),
                },
            }

    # --------------------------------------------------------------- events

    def billing_list_events(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        kind = query.get("kind")
        family_id = query.get("family_id")
        with self.lock:
            events = list(self.state["billing_events"])
            if kind:
                events = [e for e in events if e.get("kind") == str(kind)]
            if family_id:
                events = [e for e in events
                          if e.get("family_id") == str(family_id)
                          or e.get("detail", {}).get("family_id") == str(family_id)]
            events.sort(key=lambda e: int(e.get("seq", 0)))
            return {"ok": True, "events": copy.deepcopy(events)}
