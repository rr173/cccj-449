"""Mid-term class-swap invitations (学期中换班邀约) with group-safe seats.

Domain model (see README "学期中换班" section)
---------------------------------------------
* The registrar opens one swap campaign at a time: a fixed set of
  participating classes, each with a fixed seat capacity, plus one unified
  switch minute.  The campaign starts from the current enrollment list —
  every participating class must already be within its capacity and no
  student may hold two seats among the participating classes at the same
  minute.  Capacities stay fixed until the switch.
* A parent files one pending application per student: swap the student out
  of their current participating class into one or more preferred
  participating classes (ordered).  Ordinary enrollment still works but must
  respect participating-class capacities and the one-seat-per-student rule.
* When the registrar asks for a batch of invitations, the service selects
  the largest set of still-uninvited valid applications that can swap
  simultaneously (each student gets at most one target class; ring swaps
  between full classes are allowed).  Ties are broken by application
  registration order, then by each applicant's preference order.  The exact
  selection is a min-cost circulation with super-increasing integer weights
  (see :func:`select_swap_assignment`).
* A published group has fixed members, destinations and a confirmation
  deadline (never later than the switch minute).  Several groups may be
  pending at once, but one student is only ever in one group.  Capacity is
  reserved conservatively: whatever each pending group later does (close or
  void) independently, seats remain sufficient; seats a pending group may
  free are usable only by that group itself.
* Every parent decides only their own invitation.  The group closes only
  when every member agrees before the deadline; original seats are held
  until the switch minute, when all members enter their new classes
  together.  A rejection — or a deadline passing without full agreement —
  voids the whole group: the rejecter's application exits, everyone else's
  application returns to the pool keeping its registration order.  Closed
  destinations are never rewritten by later invitations.
* Settlement follows the enrollment effective at each minute: before the
  switch minute the original class bills, from the switch minute the new
  class bills (its own price and course subsidy rules).  Closing a group
  materializes time-bounded enrollments, so backfilled or corrected
  pre-switch attendance still finds the old class enrollment, presence
  intervals crossing the switch minute only count the seated portions, and
  unclosed invitations create no new-class billing eligibility.  Family and
  per-enrollment subsidy eligibility carry over to the new class.

Everything runs inside the existing Service re-entrant lock and the same
atomically persisted JSON state document.
"""

from __future__ import annotations

import copy
import time
from typing import Any

from .billing import enrollment_key, enrollment_periods, require_request_id
from .errors import BadRequest, Conflict, NotFound
from .rational_utils import parse_int
from .time_utils import parse_minute

SWAP_SCHEMA_VERSION = 1

# State sections added to the Service state document.
SWAP_STATE_KEYS = (
    "swap_sessions",
    "swap_applications",
    "swap_invitation_groups",
    "swap_events",
)

_INF_INTERVAL = 10**15


# ---------------------------------------------------------------------------
# Enrollment validity helpers
# ---------------------------------------------------------------------------

def enrollment_valid_at(enrollment: dict[str, Any], minute: int) -> bool:
    """True when the enrollment record holds a seat at ``minute``."""
    for period in enrollment_periods(enrollment):
        valid_from = period["valid_from_minute"]
        valid_until = period["valid_until_minute"]
        if valid_from is not None and minute < int(valid_from):
            continue
        if valid_until is not None and minute >= int(valid_until):
            continue
        return True
    return False


def enrollment_validity_intervals(
        enrollment: dict[str, Any]) -> list[tuple[int, int]]:
    """Seat-holding intervals of the record, with generous sentinels."""
    intervals = []
    for period in enrollment_periods(enrollment):
        valid_from = period["valid_from_minute"]
        valid_until = period["valid_until_minute"]
        start = -_INF_INTERVAL if valid_from is None else int(valid_from)
        end = _INF_INTERVAL if valid_until is None else int(valid_until)
        intervals.append((start, end))
    return intervals


# ---------------------------------------------------------------------------
# Exact batch selection via min-cost circulation
# ---------------------------------------------------------------------------

class _Residual:
    __slots__ = ("to", "rev", "cap", "cost")

    def __init__(self, to: int, rev: int, cap: int, cost: int):
        self.to = to
        self.rev = rev
        self.cap = cap
        self.cost = cost


def _add_residual_edge(graph: list[list[_Residual]], u: int, v: int,
                       cap: int, cost: int) -> _Residual:
    forward = _Residual(v, len(graph[v]), cap, cost)
    backward = _Residual(u, len(graph[u]), 0, -cost)
    graph[u].append(forward)
    graph[v].append(backward)
    return forward


def _min_cost_flow(node_count: int, arcs: list[tuple[int, int, int, int]],
                   source: int, sink: int, required: int,
                   ) -> tuple[int, int, list[_Residual]]:
    """Successive-shortest-path min-cost flow (Bellman-Ford rounds).

    ``arcs`` are ``(u, v, capacity, cost)``.  Returns ``(flow, cost, arcs)``
    where the returned arcs are the residual forward arcs in insertion order
    (``arc.cap`` is the *remaining* capacity).  Deterministic: nodes and arcs
    are relaxed in insertion order.
    """
    graph: list[list[_Residual]] = [[] for _ in range(node_count)]
    forward: list[_Residual] = []
    for u, v, cap, cost in arcs:
        forward.append(_add_residual_edge(graph, u, v, cap, cost))
    flow = 0
    total_cost = 0
    while flow < required:
        dist: list[int | None] = [None] * node_count
        prev_node = [-1] * node_count
        prev_edge = [-1] * node_count
        dist[source] = 0
        for _ in range(node_count):
            updated = False
            for u in range(node_count):
                du = dist[u]
                if du is None:
                    continue
                for index, arc in enumerate(graph[u]):
                    if arc.cap <= 0:
                        continue
                    candidate = du + arc.cost
                    if dist[arc.to] is None or candidate < dist[arc.to]:
                        dist[arc.to] = candidate
                        prev_node[arc.to] = u
                        prev_edge[arc.to] = index
                        updated = True
            if not updated:
                break
        if dist[sink] is None:
            break
        bottleneck = required - flow
        node = sink
        while node != source:
            arc = graph[prev_node[node]][prev_edge[node]]
            bottleneck = min(bottleneck, arc.cap)
            node = prev_node[node]
        node = sink
        while node != source:
            arc = graph[prev_node[node]][prev_edge[node]]
            arc.cap -= bottleneck
            graph[node][arc.rev].cap += bottleneck
            node = prev_node[node]
        flow += bottleneck
        total_cost += bottleneck * dist[sink]
    return flow, total_cost, forward


def select_swap_assignment(applications: list[dict[str, Any]],
                           slack: dict[str, int]) -> list[tuple[int, str]]:
    """Choose the lexicographically optimal simultaneous swap assignment.

    ``applications`` are registration-ordered dicts with ``from_course_id``
    and ``preferences`` (ordered target course ids).  ``slack[course]`` is
    the number of net arrivals the course can still absorb (capacity minus
    seats already reserved).  Returns ``[(application_index, target)]``.

    Optimality order (exactly the business rule):

    1. maximize the number of assigned applications;
    2. for equal counts, prefer satisfying earlier-registered applications
       (lexicographic over the registration-ordered choice vector);
    3. for equal chosen sets, prefer (in the same order) each applicant's
       earlier preference.

    The problem is solved as a min-cost circulation.  A chosen application
    is one unit of flow ``class(target) -> app -> class(origin)``: the app
    consumes a seat at its target and frees one at its origin.  Class nodes
    may additionally inject up to ``slack`` units from the source (free
    seats) and drain any excess to the sink, which encodes
    ``arrivals - departures <= slack`` per class — so ring swaps between
    full classes (net zero) are feasible.  Every negative-cost arc is
    pre-saturated and the residual balancing problem has only non-negative
    costs, so successive shortest paths give the exact optimum.

    Objective weights are exact big integers with a super-increasing
    hierarchy (count weight > registration weights > preference penalties),
    which makes the total cost injective over distinct solutions: the
    minimum-cost circulation *is* the unique business-optimal assignment.
    """
    n = len(applications)
    if n == 0:
        return []
    courses = sorted(slack.keys())
    class_node = {course: 2 + index for index, course in enumerate(courses)}
    class_count = len(courses)
    source, sink = 0, 1

    def app_in(i: int) -> int:
        return 2 + class_count + 2 * i

    def app_out(i: int) -> int:
        return 2 + class_count + 2 * i + 1

    super_source = 2 + class_count + 2 * n
    super_sink = super_source + 1
    node_count = super_sink + 1

    max_prefs = max(len(app["preferences"]) for app in applications)
    pen_base = max_prefs + 1
    pen_scale = pen_base ** n
    # pen(i, r) = r * pen_base^(n-1-i); order_weight(i) = pen_scale * 3^(n-1-i);
    # count_weight = pen_scale * 3^(n+1).  Each level strictly dominates the
    # sum of everything below it, so costs are injective over solutions.
    pen_unit = [pen_base ** (n - 1 - i) for i in range(n)]
    order_weight = [pen_scale * (3 ** (n - 1 - i)) for i in range(n)]
    count_weight = pen_scale * (3 ** (n + 1))

    arcs: list[tuple[int, int, int, int]] = []
    big = 10 ** 9
    for course in courses:
        seats = int(slack[course])
        if seats > 0:
            arcs.append((source, class_node[course], seats, 0))
        arcs.append((class_node[course], sink, big, 0))
    arcs.append((sink, source, big, 0))

    io_arc_index: list[int] = []
    pref_return_arcs: list[list[tuple[str, int]]] = []
    out_degree = {course: 0 for course in courses}
    for i, app in enumerate(applications):
        prefs = list(app["preferences"])
        k = len(prefs)
        arcs.append((super_source, app_in(i), k, 0))
        io_arc_index.append(len(arcs))
        arcs.append((app_in(i), app_out(i), 1, 0))
        arcs.append((app_out(i), class_node[app["from_course_id"]], 1, 0))
        returns: list[tuple[str, int]] = []
        for rank, target in enumerate(prefs):
            # Pre-saturated forward arc class(target)->app_in with cost
            # -(count_weight + order_weight[i]) + rank * pen_unit[i]; only
            # its residual backward arc app_in->class(target) remains, with
            # the negated (positive) cost below.
            backward_cost = (count_weight + order_weight[i]) - rank * pen_unit[i]
            arcs.append((app_in(i), class_node[target], 1, backward_cost))
            returns.append((target, len(arcs) - 1))
            out_degree[target] += 1
        pref_return_arcs.append(returns)

    required = 0
    for course in courses:
        degree = out_degree[course]
        if degree > 0:
            arcs.append((class_node[course], super_sink, degree, 0))
        required += degree

    flow, _cost, residual = _min_cost_flow(node_count, arcs, super_source,
                                           super_sink, required)
    if flow < required:  # construction guarantees feasibility
        raise RuntimeError("internal: swap balancing flow is infeasible")

    assignment: list[tuple[int, str]] = []
    for i in range(n):
        io_arc = residual[io_arc_index[i]]
        if io_arc.cap != 0:  # the single in->out unit was not used
            continue
        kept = None
        for target, arc_index in pref_return_arcs[i]:
            if residual[arc_index].cap == 1:  # not returned: the kept target
                kept = target
                break
        if kept is None:
            raise RuntimeError("internal: chosen application has no target")
        assignment.append((i, kept))
    return assignment


# ---------------------------------------------------------------------------
# Normalization helpers
# ---------------------------------------------------------------------------

def normalize_class_capacities(payload: dict[str, Any]) -> dict[str, int]:
    """Normalize the participating-class capacity declaration."""
    raw = payload.get("classes", payload.get("participating_classes",
                                             payload.get("class_capacities")))
    capacities_arg = payload.get("capacities")
    result: dict[str, int] = {}

    def add(course_id: Any, capacity: Any) -> None:
        cid = str(course_id or "").strip()
        if not cid:
            raise BadRequest("participating class course_id must not be empty")
        cap = parse_int(capacity, f"capacity of class {cid}", minimum=1,
                        maximum=10**9)
        if cid in result:
            raise BadRequest(f"participating class {cid} is listed twice")
        result[cid] = cap

    if isinstance(raw, dict):
        for cid, cap in raw.items():
            add(cid, cap)
    elif isinstance(raw, list):
        for index, item in enumerate(raw):
            if isinstance(item, dict):
                cid = item.get("course_id", item.get("id", item.get("course")))
                cap = item.get("capacity", item.get("max_students",
                                                    item.get("seat_limit")))
                add(cid, cap)
            else:
                if not isinstance(capacities_arg, dict) or str(item) not in capacities_arg:
                    raise BadRequest(
                        f"classes[{index}] names course {item!r} but no capacity "
                        "was given (use objects with course_id/capacity or a "
                        "capacities mapping)")
                add(item, capacities_arg[str(item)])
    else:
        raise BadRequest(
            "classes is required: a list of {course_id, capacity} or a "
            "{course_id: capacity} mapping")
    if not result:
        raise BadRequest("at least one participating class is required")
    return result


def normalize_preferences(raw: Any, field: str = "preferences") -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise BadRequest(f"{field} must be a non-empty ordered list of target classes")
    prefs: list[str] = []
    for index, item in enumerate(raw):
        cid = str(item or "").strip()
        if not cid:
            raise BadRequest(f"{field}[{index}] must not be empty")
        if cid in prefs:
            raise BadRequest(f"{field} lists class {cid} more than once")
        prefs.append(cid)
    return prefs


# ---------------------------------------------------------------------------
# Service mixin: every method runs under the Service RLock.
# ---------------------------------------------------------------------------

class SwapMixin:
    # The concrete Service provides: state, lock, new_id, next_seq,
    # now_minute, _write_unlocked, _billing_event_locked.

    # ------------------------------------------------------------- events

    def _swap_event_locked(self, kind: str, request_id: str,
                           **detail: Any) -> dict[str, Any]:
        event = {
            "id": self.new_id("SEVT"),
            "seq": int(self.state.get("seq", 0)),
            "kind": kind,
            "at_minute": self.now_minute(),
            "wall_time": time.time(),
            "request_id": request_id,
            **detail,
        }
        self.state["swap_events"].append(event)
        return event

    # ------------------------------------------------------------- lookups

    def _swap_session_status(self, session: dict[str, Any], now: int) -> str:
        return "open" if now < int(session["switch_minute"]) else "switched"

    def _swap_active_session_locked(self, now: int) -> dict[str, Any] | None:
        for session in self.state["swap_sessions"].values():
            if self._swap_session_status(session, now) == "open":
                return session
        return None

    def _swap_get_session_locked(self, session_id: str) -> dict[str, Any]:
        session = self.state["swap_sessions"].get(str(session_id))
        if session is None:
            raise NotFound("swap session", session_id)
        return session

    def _swap_occupancy_locked(self, course_id: str, minute: int) -> int:
        count = 0
        for enrollment in self.state["billing_enrollments"].values():
            if str(enrollment["course_id"]) != course_id:
                continue
            if enrollment_valid_at(enrollment, minute):
                count += 1
        return count

    def _swap_roster_locked(self, course_id: str, minute: int) -> list[dict[str, Any]]:
        roster = []
        students = self.state["billing_students"]
        for enrollment in self.state["billing_enrollments"].values():
            if str(enrollment["course_id"]) != course_id:
                continue
            if not enrollment_valid_at(enrollment, minute):
                continue
            student_id = str(enrollment["student_id"])
            student = students.get(student_id, {})
            roster.append({
                "student_id": student_id,
                "student_name": student.get("name", student_id),
                "family_id": student.get("family_id"),
                "enrollment_key": enrollment["key"],
                "subsidy_eligible": bool(enrollment.get("subsidy_eligible", True)),
            })
        roster.sort(key=lambda item: item["student_id"])
        return roster

    @staticmethod
    def _swap_group_delta(group: dict[str, Any]) -> dict[str, int]:
        delta: dict[str, int] = {}
        for member in group["members"]:
            delta[member["from_course_id"]] = delta.get(member["from_course_id"], 0) - 1
            delta[member["to_course_id"]] = delta.get(member["to_course_id"], 0) + 1
        return delta

    def _swap_pending_groups_locked(self, session_id: str) -> list[dict[str, Any]]:
        groups = [g for g in self.state["swap_invitation_groups"].values()
                  if g.get("session_id") == session_id and g.get("status") == "pending"]
        groups.sort(key=lambda g: int(g.get("seq", 0)))
        return groups

    def _swap_future_reserved_locked(self, session: dict[str, Any],
                                     course_id: str) -> int:
        """Seats certainly/worst-case occupied at the switch minute.

        Confirmed (closed-group) moves are already materialized as
        time-bounded enrollments, so occupancy at the switch minute includes
        them.  Each *pending* group reserves only its net arrivals: seats it
        may free are usable by that group alone.
        """
        switch_minute = int(session["switch_minute"])
        reserved = self._swap_occupancy_locked(course_id, switch_minute)
        for group in self._swap_pending_groups_locked(session["id"]):
            delta = self._swap_group_delta(group)
            reserved += max(0, delta.get(course_id, 0))
        return reserved

    # ------------------------------------------------------------- expiry

    def _swap_expire_locked(self, now: int) -> list[dict[str, Any]]:
        """Void pending groups whose confirmation deadline has passed."""
        expired = []
        for group in self.state["swap_invitation_groups"].values():
            if group.get("status") != "pending":
                continue
            if now <= int(group["confirm_deadline_minute"]):
                continue
            self._swap_void_group_locked(group, now, "expired")
            expired.append(group)
        return expired

    def _swap_tick_locked(self, now: int) -> None:
        """Expire due groups and persist if anything changed (for reads)."""
        if self._swap_expire_locked(now):
            self._write_unlocked()

    # ------------------------------------------------------------- views

    def _swap_session_view_locked(self, session: dict[str, Any],
                                  now: int) -> dict[str, Any]:
        classes = []
        for course_id, capacity in session["classes"].items():
            course = self.state["courses"].get(course_id, {})
            pending_in = 0
            pending_out = 0
            for group in self._swap_pending_groups_locked(session["id"]):
                delta = self._swap_group_delta(group)
                pending_in += max(0, delta.get(course_id, 0))
                pending_out += max(0, -delta.get(course_id, 0))
            classes.append({
                "course_id": course_id,
                "course_name": course.get("name", course_id),
                "capacity": int(capacity),
                "current_count": self._swap_occupancy_locked(course_id, now),
                "confirmed_switch_count": self._swap_occupancy_locked(
                    course_id, int(session["switch_minute"])),
                "pending_invited_in": pending_in,
                "pending_invited_out": pending_out,
            })
        applications = [a for a in self.state["swap_applications"].values()
                        if a.get("session_id") == session["id"]]
        groups = [g for g in self.state["swap_invitation_groups"].values()
                  if g.get("session_id") == session["id"]]

        def by_status(items: list[dict[str, Any]]) -> dict[str, int]:
            counts: dict[str, int] = {}
            for item in items:
                counts[item["status"]] = counts.get(item["status"], 0) + 1
            return counts

        return {
            "id": session["id"],
            "status": self._swap_session_status(session, now),
            "switch_minute": int(session["switch_minute"]),
            "now_minute": now,
            "classes": classes,
            "application_count": len(applications),
            "applications_by_status": by_status(applications),
            "group_count": len(groups),
            "groups_by_status": by_status(groups),
            "note": session.get("note", ""),
            "created_at_minute": session.get("created_at_minute"),
            "request_id": session.get("request_id"),
        }

    def _swap_application_view_locked(self, application: dict[str, Any]) -> dict[str, Any]:
        view = copy.deepcopy(application)
        student = self.state["billing_students"].get(application["student_id"], {})
        view["student_name"] = student.get("name", application["student_id"])
        return view

    def _swap_group_view_locked(self, group: dict[str, Any]) -> dict[str, Any]:
        view = copy.deepcopy(group)
        students = self.state["billing_students"]
        for member in view["members"]:
            student = students.get(member["student_id"], {})
            member["student_name"] = student.get("name", member["student_id"])
        view["member_count"] = len(view["members"])
        view["pending_decisions"] = sum(
            1 for m in view["members"] if m["decision"] == "pending")
        return view

    # ------------------------------------------------------------- overview

    def swap_overview(self) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            active = self._swap_active_session_locked(now)
            return {
                "ok": True,
                "schema_version": SWAP_SCHEMA_VERSION,
                "now_minute": now,
                "active_session_id": active["id"] if active else None,
                "counts": {
                    "sessions": len(self.state["swap_sessions"]),
                    "applications": len(self.state["swap_applications"]),
                    "invitation_groups": len(self.state["swap_invitation_groups"]),
                    "events": len(self.state["swap_events"]),
                },
                "endpoints": [
                    "GET/POST /api/swap/sessions",
                    "GET /api/swap/sessions/{session_id}",
                    "GET /api/swap/sessions/{session_id}/roster",
                    "POST /api/swap/sessions/{session_id}/invitations",
                    "GET/POST /api/swap/applications",
                    "GET /api/swap/applications/{application_id}",
                    "POST /api/swap/applications/{application_id}/withdraw",
                    "GET /api/swap/invitations",
                    "GET /api/swap/invitations/{group_id}",
                    "POST /api/swap/invitations/{group_id}/respond",
                    "GET /api/swap/events",
                ],
            }

    # ------------------------------------------------------------- sessions

    def swap_list_sessions(self) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            sessions = sorted(self.state["swap_sessions"].values(),
                              key=lambda s: (int(s["switch_minute"]), str(s["id"])))
            return {"ok": True, "now_minute": now,
                    "sessions": [self._swap_session_view_locked(s, now)
                                 for s in sessions]}

    def swap_create_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            now = self.now_minute()
            self._swap_expire_locked(now)
            session_id = str(payload.get("id", payload.get("session_id"))
                             or self.new_id("SWP"))
            if session_id in self.state["swap_sessions"]:
                raise Conflict("SWAP_SESSION_EXISTS",
                               f"swap session {session_id} already exists")
            active = self._swap_active_session_locked(now)
            if active is not None:
                raise Conflict(
                    "SWAP_SESSION_ACTIVE",
                    f"swap session {active['id']} is still open "
                    f"(switch minute {active['switch_minute']}); only one "
                    "mid-term swap campaign runs at a time",
                    {"active_session_id": active["id"]})
            switch_minute = parse_minute(
                payload.get("switch_minute", payload.get(
                    "switch_at", payload.get("switchover_minute"))),
                "switch_minute", minimum=-10**12)
            if switch_minute <= now:
                raise BadRequest(
                    f"switch_minute {switch_minute} must be after the current "
                    f"minute {now}")
            classes = normalize_class_capacities(payload)
            missing = [cid for cid in classes if cid not in self.state["courses"]]
            if missing:
                raise NotFound("course", ", ".join(sorted(missing)))

            # The campaign starts from the current enrollment list: every
            # participating class must be within its capacity, now and at
            # the switch minute.
            for cid, capacity in classes.items():
                for probe in (now, switch_minute):
                    count = self._swap_occupancy_locked(cid, probe)
                    if count > int(capacity):
                        raise Conflict(
                            "SWAP_CAPACITY_EXCEEDED",
                            f"class {cid} currently seats {count} students at "
                            f"minute {probe}, above the registered capacity "
                            f"{capacity}",
                            {"course_id": cid, "capacity": int(capacity),
                             "count": count, "at_minute": probe})

            # One student holds at most one seat among participating classes
            # at any minute.
            by_student: dict[str, list[tuple[int, int, str]]] = {}
            for enrollment in self.state["billing_enrollments"].values():
                cid = str(enrollment["course_id"])
                if cid not in classes:
                    continue
                for start, end in enrollment_validity_intervals(enrollment):
                    by_student.setdefault(
                        str(enrollment["student_id"]), []).append((start, end, cid))
            for student_id, intervals in sorted(by_student.items()):
                ordered = sorted(intervals)
                for left, right in zip(ordered, ordered[1:]):
                    if left[1] > right[0]:
                        raise Conflict(
                            "SWAP_STUDENT_DOUBLE_SEAT",
                            f"student {student_id} holds seats in both "
                            f"{left[2]} and {right[2]} among the "
                            "participating classes",
                            {"student_id": student_id,
                             "classes": [left[2], right[2]]})

            session = {
                "id": session_id,
                "classes": {cid: int(cap) for cid, cap in classes.items()},
                "switch_minute": switch_minute,
                "note": payload.get("note", ""),
                "created_at_minute": now,
                "request_id": request_id,
            }
            self.state["swap_sessions"][session_id] = session
            self._swap_event_locked(
                "swap_session_created", request_id, session_id=session_id,
                classes=copy.deepcopy(session["classes"]),
                switch_minute=switch_minute)
            self._write_unlocked()
            return {"ok": True,
                    "session": self._swap_session_view_locked(session, now)}

    def swap_get_session(self, session_id: str) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            session = self._swap_get_session_locked(session_id)
            return {"ok": True,
                    "session": self._swap_session_view_locked(session, now)}

    def swap_session_roster(self, session_id: str,
                            query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            session = self._swap_get_session_locked(session_id)
            switch_minute = int(session["switch_minute"])

            def roster_at(minute: int) -> list[dict[str, Any]]:
                rows = []
                for course_id, capacity in session["classes"].items():
                    students = self._swap_roster_locked(course_id, minute)
                    rows.append({
                        "course_id": course_id,
                        "capacity": int(capacity),
                        "count": len(students),
                        "students": students,
                    })
                return rows

            result: dict[str, Any] = {
                "ok": True,
                "session": self._swap_session_view_locked(session, now),
                "current_roster": roster_at(now),
                "confirmed_switch_roster": roster_at(switch_minute),
                "invitation_groups": [
                    self._swap_group_view_locked(group)
                    for group in sorted(
                        (g for g in self.state["swap_invitation_groups"].values()
                         if g.get("session_id") == session["id"]),
                        key=lambda g: int(g.get("seq", 0)))
                ],
            }
            if query.get("at_minute") is not None:
                at = parse_minute(query["at_minute"], "at_minute",
                                  minimum=-10**12)
                result["queried_minute"] = at
                result["queried_roster"] = roster_at(at)
            return result

    # ------------------------------------------------------------- applications

    def swap_list_applications(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            applications = list(self.state["swap_applications"].values())
            if query.get("session_id"):
                applications = [a for a in applications
                                if a.get("session_id") == str(query["session_id"])]
            if query.get("student_id"):
                applications = [a for a in applications
                                if a.get("student_id") == str(query["student_id"])]
            if query.get("status"):
                applications = [a for a in applications
                                if a.get("status") == str(query["status"])]
            applications.sort(key=lambda a: int(a.get("seq", 0)))
            return {"ok": True, "now_minute": now,
                    "applications": [self._swap_application_view_locked(a)
                                     for a in applications]}

    def swap_get_application(self, application_id: str) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            application = self.state["swap_applications"].get(str(application_id))
            if application is None:
                raise NotFound("swap application", application_id)
            return {"ok": True,
                    "application": self._swap_application_view_locked(application)}

    def swap_create_application(self, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            now = self.now_minute()
            self._swap_expire_locked(now)
            session_id = payload.get("session_id")
            if session_id:
                session = self._swap_get_session_locked(str(session_id))
            else:
                session = self._swap_active_session_locked(now)
                if session is None:
                    raise Conflict("SWAP_NO_ACTIVE_SESSION",
                                   "no open swap session; register one first")
            if self._swap_session_status(session, now) != "open":
                raise Conflict("SWAP_SESSION_CLOSED",
                               f"swap session {session['id']} switched at "
                               f"{session['switch_minute']}; applications are closed")
            classes = session["classes"]
            student_id = str(payload.get("student_id") or "")
            student = self.state["billing_students"].get(student_id)
            if not student_id or student is None:
                raise NotFound("student", student_id or "<missing>")

            # The origin is the participating class the student currently
            # holds a seat in.
            seated = []
            for enrollment in self.state["billing_enrollments"].values():
                if str(enrollment["student_id"]) != student_id:
                    continue
                cid = str(enrollment["course_id"])
                if cid in classes and enrollment_valid_at(enrollment, now):
                    seated.append(cid)
            if not seated:
                raise Conflict(
                    "SWAP_NOT_ENROLLED",
                    f"student {student_id} holds no seat in any participating "
                    "class of the swap session",
                    {"student_id": student_id,
                     "participating_classes": sorted(classes)})
            if len(seated) > 1:
                raise Conflict(
                    "SWAP_STUDENT_DOUBLE_SEAT",
                    f"student {student_id} holds seats in several "
                    f"participating classes: {sorted(seated)}",
                    {"student_id": student_id, "classes": sorted(seated)})
            origin = seated[0]
            explicit_from = payload.get("from_course_id", payload.get("from_course"))
            if explicit_from is not None and str(explicit_from) != origin:
                raise Conflict(
                    "SWAP_ORIGIN_MISMATCH",
                    f"student {student_id} currently sits in {origin}, not "
                    f"{explicit_from}",
                    {"student_id": student_id, "current_course_id": origin})

            preferences = normalize_preferences(
                payload.get("preferences", payload.get(
                    "targets", payload.get("preferred_course_ids"))))
            for target in preferences:
                if target not in classes:
                    raise BadRequest(
                        f"preference {target} is not a participating class of "
                        f"swap session {session['id']}")
                if target == origin:
                    raise BadRequest(
                        f"preference {target} equals the current class {origin}")

            for other in self.state["swap_applications"].values():
                if (other.get("session_id") != session["id"]
                        or other.get("student_id") != student_id):
                    continue
                if other.get("status") in {"pending", "invited"}:
                    raise Conflict(
                        "SWAP_APPLICATION_PENDING",
                        f"student {student_id} already has an unresolved "
                        f"application {other['id']} (status {other['status']}); "
                        "only one pending application per student is kept",
                        {"application_id": other["id"], "status": other["status"]})
                if other.get("status") == "fulfilled":
                    raise Conflict(
                        "SWAP_APPLICATION_FULFILLED",
                        f"student {student_id} already closed a swap via "
                        f"application {other['id']}; a closed destination is "
                        "never rewritten by new invitations",
                        {"application_id": other["id"]})

            application_id = str(payload.get("id", payload.get("application_id"))
                                 or self.new_id("SWA"))
            if application_id in self.state["swap_applications"]:
                raise Conflict("SWAP_APPLICATION_EXISTS",
                               f"swap application {application_id} already exists")
            application = {
                "id": application_id,
                "session_id": session["id"],
                "student_id": student_id,
                "family_id": student.get("family_id"),
                "from_course_id": origin,
                "preferences": preferences,
                "status": "pending",
                "seq": self.next_seq(),
                "registered_at_minute": now,
                "invited_group_id": None,
                "resolved_at_minute": None,
                "resolved_group_id": None,
                "note": payload.get("note", ""),
                "request_id": request_id,
            }
            self.state["swap_applications"][application_id] = application
            self._swap_event_locked(
                "swap_application_registered", request_id,
                application_id=application_id, session_id=session["id"],
                student_id=student_id, from_course_id=origin,
                preferences=list(preferences))
            self._write_unlocked()
            return {"ok": True,
                    "application": self._swap_application_view_locked(application)}

    def swap_withdraw_application(self, application_id: str,
                                  payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            now = self.now_minute()
            self._swap_expire_locked(now)
            application = self.state["swap_applications"].get(str(application_id))
            if application is None:
                raise NotFound("swap application", application_id)
            if application["status"] != "pending":
                raise Conflict(
                    "SWAP_APPLICATION_NOT_PENDING",
                    f"application {application_id} is {application['status']}; "
                    "only a not-yet-invited application can be withdrawn "
                    "(an invited student responds to the invitation instead)",
                    {"application_id": application_id,
                     "status": application["status"]})
            application["status"] = "withdrawn"
            application["resolved_at_minute"] = now
            self._swap_event_locked(
                "swap_application_withdrawn", request_id,
                application_id=application_id,
                session_id=application["session_id"],
                student_id=application["student_id"])
            self._write_unlocked()
            return {"ok": True,
                    "application": self._swap_application_view_locked(application)}

    # ------------------------------------------------------------- invitations

    def swap_issue_invitations(self, session_id: str,
                               payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            now = self.now_minute()
            self._swap_expire_locked(now)
            session = self._swap_get_session_locked(session_id)
            if self._swap_session_status(session, now) != "open":
                raise Conflict("SWAP_SESSION_CLOSED",
                               f"swap session {session['id']} switched at "
                               f"{session['switch_minute']}; no new invitation "
                               "groups can be issued")
            switch_minute = int(session["switch_minute"])
            deadline_raw = payload.get("confirm_deadline_minute",
                                       payload.get("deadline_minute",
                                                   payload.get("confirm_by")))
            deadline = (switch_minute if deadline_raw is None
                        else parse_minute(deadline_raw, "confirm_deadline_minute",
                                          minimum=-10**12))
            if deadline > switch_minute or deadline < now:
                raise Conflict(
                    "SWAP_DEADLINE_INVALID",
                    f"confirmation deadline must satisfy now ({now}) <= "
                    f"deadline ({deadline}) <= switch minute "
                    f"({switch_minute})",
                    {"now_minute": now, "confirm_deadline_minute": deadline,
                     "switch_minute": switch_minute})

            # Un-invited valid applications, in registration order.
            pool = []
            for application in self.state["swap_applications"].values():
                if (application.get("session_id") != session["id"]
                        or application.get("status") != "pending"):
                    continue
                enrolled_key = enrollment_key(application["student_id"],
                                              application["from_course_id"])
                enrollment = self.state["billing_enrollments"].get(enrolled_key)
                if enrollment is None or not enrollment_valid_at(enrollment, now):
                    continue  # no longer valid: the origin seat is gone
                pool.append(application)
            pool.sort(key=lambda a: int(a.get("seq", 0)))
            if not pool:
                raise Conflict("SWAP_NO_FEASIBLE_GROUP",
                               "no un-invited valid applications to invite",
                               {"pending_applications": 0})

            # Reservable net arrivals per class: capacity minus seats already
            # certainly or worst-case occupied at the switch minute.
            slack: dict[str, int] = {}
            for course_id, capacity in session["classes"].items():
                reserved = self._swap_future_reserved_locked(session, course_id)
                slack[course_id] = int(capacity) - reserved
                if slack[course_id] < 0:
                    raise RuntimeError(
                        f"internal: negative swap slack for {course_id}")

            assignment = select_swap_assignment(pool, slack)
            if not assignment:
                raise Conflict(
                    "SWAP_NO_FEASIBLE_GROUP",
                    "no combination of pending applications can swap "
                    "simultaneously within the remaining seats",
                    {"pending_applications": len(pool),
                     "remaining_slack": slack})

            # Defensive re-check of the capacity invariant for the new group.
            delta: dict[str, int] = {}
            members = []
            for index, target in assignment:
                application = pool[index]
                delta[application["from_course_id"]] = (
                    delta.get(application["from_course_id"], 0) - 1)
                delta[target] = delta.get(target, 0) + 1
                members.append((application, target))
            for course_id, change in delta.items():
                if change > slack.get(course_id, 0):
                    raise RuntimeError(
                        f"internal: selected group exceeds slack for {course_id}")

            group_id = str(payload.get("id", payload.get("group_id"))
                           or self.new_id("SWG"))
            if group_id in self.state["swap_invitation_groups"]:
                raise Conflict("SWAP_GROUP_EXISTS",
                               f"invitation group {group_id} already exists")
            group_members = []
            for application, target in members:
                application["status"] = "invited"
                application["invited_group_id"] = group_id
                group_members.append({
                    "student_id": application["student_id"],
                    "family_id": application.get("family_id"),
                    "from_course_id": application["from_course_id"],
                    "to_course_id": target,
                    "application_id": application["id"],
                    "preference_rank": application["preferences"].index(target),
                    "decision": "pending",
                    "decided_at_minute": None,
                    "request_id": None,
                })
            group = {
                "id": group_id,
                "session_id": session["id"],
                "seq": self.next_seq(),
                "status": "pending",
                "members": group_members,
                "confirm_deadline_minute": deadline,
                "switch_minute": switch_minute,
                "issued_at_minute": now,
                "closed_at_minute": None,
                "voided_at_minute": None,
                "void_reason": None,
                "rejected_by_student_id": None,
                "request_id": request_id,
            }
            self.state["swap_invitation_groups"][group_id] = group
            self._swap_event_locked(
                "swap_invitation_issued", request_id, group_id=group_id,
                session_id=session["id"],
                confirm_deadline_minute=deadline,
                members=[{"student_id": m["student_id"],
                          "from_course_id": m["from_course_id"],
                          "to_course_id": m["to_course_id"],
                          "application_id": m["application_id"]}
                         for m in group_members])
            self._write_unlocked()
            return {
                "ok": True,
                "session_id": session["id"],
                "group": self._swap_group_view_locked(group),
                "selection": {
                    "pool_size": len(pool),
                    "selected_count": len(group_members),
                    "remaining_slack_before": slack,
                    "unselected_application_ids": [
                        a["id"] for a in pool
                        if a["status"] == "pending"],
                },
            }

    def swap_list_invitations(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            groups = list(self.state["swap_invitation_groups"].values())
            if query.get("session_id"):
                groups = [g for g in groups
                          if g.get("session_id") == str(query["session_id"])]
            if query.get("status"):
                groups = [g for g in groups
                          if g.get("status") == str(query["status"])]
            groups.sort(key=lambda g: int(g.get("seq", 0)))
            return {"ok": True, "now_minute": now,
                    "invitation_groups": [self._swap_group_view_locked(g)
                                          for g in groups]}

    def swap_get_invitation(self, group_id: str) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute()
            self._swap_tick_locked(now)
            group = self.state["swap_invitation_groups"].get(str(group_id))
            if group is None:
                raise NotFound("swap invitation group", group_id)
            return {"ok": True, "group": self._swap_group_view_locked(group)}

    # ------------------------------------------------------------- responses

    def _swap_close_group_locked(self, group: dict[str, Any], now: int,
                                 request_id: str) -> None:
        """Close a fully agreed group: seats move at the switch minute."""
        switch_minute = int(group["switch_minute"])
        enrollments = self.state["billing_enrollments"]
        # Pre-flight the whole group first: a close is all-or-nothing.
        for member in group["members"]:
            old_key = enrollment_key(member["student_id"],
                                     member["from_course_id"])
            if old_key not in enrollments:
                raise RuntimeError(
                    f"internal: origin enrollment {old_key} missing at close")
        for member in group["members"]:
            student_id = member["student_id"]
            from_course = member["from_course_id"]
            to_course = member["to_course_id"]
            application = self.state["swap_applications"][member["application_id"]]
            application["status"] = "fulfilled"
            application["resolved_at_minute"] = now
            application["resolved_group_id"] = group["id"]

            old_enrollment = enrollments[enrollment_key(student_id, from_course)]
            # The original seat is held until the switch minute.
            old_periods = enrollment_periods(old_enrollment)
            for period in old_periods:
                p_from = period["valid_from_minute"]
                p_until = period["valid_until_minute"]
                if (p_from is None or int(p_from) < switch_minute) and \
                        (p_until is None or int(p_until) > switch_minute):
                    period["valid_until_minute"] = switch_minute
            old_enrollment["validity_periods"] = old_periods
            old_enrollment.pop("valid_from_minute", None)
            old_enrollment.pop("valid_until_minute", None)

            # The new seat starts at the switch minute.  The student may
            # already have a historical (ended) record for the target class
            # — e.g. swapped the other way in an earlier campaign — so
            # append a fresh validity period instead of failing.
            new_key = enrollment_key(student_id, to_course)
            target = enrollments.get(new_key)
            if target is None:
                target = {
                    "key": new_key,
                    "student_id": student_id,
                    "course_id": to_course,
                    "enrolled_at_minute": now,
                    "request_id": request_id,
                    "validity_periods": [],
                }
                enrollments[new_key] = target
            target_periods = enrollment_periods(target)
            for period in target_periods:
                p_from = period["valid_from_minute"]
                p_until = period["valid_until_minute"]
                if (p_from is None or int(p_from) < switch_minute) and \
                        (p_until is None or int(p_until) > switch_minute):
                    raise RuntimeError(
                        f"internal: target enrollment {new_key} already holds "
                        f"the seat at the switch minute")
            target_periods.append({"valid_from_minute": switch_minute,
                                   "valid_until_minute": None})
            target["validity_periods"] = target_periods
            target.pop("valid_from_minute", None)
            target.pop("valid_until_minute", None)
            # The swap preserves the student's own subsidy eligibility;
            # the new class brings its own price and course rules.
            target["subsidy_eligible"] = bool(
                old_enrollment.get("subsidy_eligible", True))
            target["note"] = f"swap-in from {from_course} via group {group['id']}"
            target["swap"] = {
                "session_id": group["session_id"],
                "group_id": group["id"],
                "from_course_id": from_course,
                "switch_minute": switch_minute,
            }
            self._billing_event_locked(
                "enrollment_switched", request_id,
                family_id=member.get("family_id"),
                student_id=student_id, from_course_id=from_course,
                to_course_id=to_course, switch_minute=switch_minute,
                swap_group_id=group["id"], swap_session_id=group["session_id"])
        group["status"] = "closed"
        group["closed_at_minute"] = now
        self._swap_event_locked(
            "swap_group_closed", request_id, group_id=group["id"],
            session_id=group["session_id"],
            members=[{"student_id": m["student_id"],
                      "from_course_id": m["from_course_id"],
                      "to_course_id": m["to_course_id"]}
                     for m in group["members"]])

    def _swap_void_group_locked(self, group: dict[str, Any], now: int,
                                reason: str,
                                rejecter_student_id: str | None = None,
                                request_id: str = "system") -> None:
        group["status"] = "void_rejected" if reason == "rejected" else "void_expired"
        group["voided_at_minute"] = now
        group["void_reason"] = reason
        group["rejected_by_student_id"] = rejecter_student_id
        for member in group["members"]:
            application = self.state["swap_applications"][member["application_id"]]
            if (rejecter_student_id is not None
                    and member["student_id"] == rejecter_student_id):
                # The rejecter's application exits the campaign.
                application["status"] = "rejected"
                application["resolved_at_minute"] = now
                application["resolved_group_id"] = group["id"]
            else:
                # Everyone else returns to the pool, registration order kept.
                application["status"] = "pending"
                application["invited_group_id"] = None
        self._swap_event_locked(
            "swap_group_voided", request_id,
            group_id=group["id"], session_id=group["session_id"],
            void_reason=reason, rejected_by_student_id=rejecter_student_id,
            members=[m["student_id"] for m in group["members"]])

    def swap_respond_invitation(self, group_id: str,
                                payload: dict[str, Any]) -> dict[str, Any]:
        request_id = require_request_id(payload)
        with self.lock:
            now = self.now_minute()
            self._swap_expire_locked(now)
            group = self.state["swap_invitation_groups"].get(str(group_id))
            if group is None:
                raise NotFound("swap invitation group", group_id)
            if group["status"] != "pending":
                raise Conflict(
                    "SWAP_GROUP_NOT_PENDING",
                    f"invitation group {group_id} is {group['status']}; "
                    "responses are only accepted while pending and before "
                    "the confirmation deadline",
                    {"group_id": group_id, "status": group["status"]})
            student_id = str(payload.get("student_id") or "")
            decision_raw = str(payload.get("decision") or "").strip().lower()
            if decision_raw in {"accept", "accepted", "agree", "agreed",
                                "confirm", "confirmed", "yes"}:
                decision = "accepted"
            elif decision_raw in {"reject", "rejected", "decline", "declined",
                                  "refuse", "refused", "no"}:
                decision = "rejected"
            else:
                raise BadRequest("decision must be accept or reject")
            member = next((m for m in group["members"]
                           if m["student_id"] == student_id), None)
            if member is None:
                raise Conflict(
                    "SWAP_NOT_A_MEMBER",
                    f"student {student_id} is not a member of invitation "
                    f"group {group_id}; each parent may only decide their "
                    "own invitation",
                    {"group_id": group_id, "student_id": student_id})
            if payload.get("family_id") is not None and \
                    str(payload["family_id"]) != str(member.get("family_id")):
                raise Conflict(
                    "SWAP_FAMILY_MISMATCH",
                    f"family {payload['family_id']} does not match student "
                    f"{student_id}'s family {member.get('family_id')}; each "
                    "parent may only decide their own invitation",
                    {"group_id": group_id, "student_id": student_id})
            if member["decision"] != "pending":
                raise Conflict(
                    "SWAP_RESPONSE_ALREADY_RECORDED",
                    f"student {student_id} already responded "
                    f"'{member['decision']}' to group {group_id}",
                    {"group_id": group_id, "student_id": student_id,
                     "recorded_decision": member["decision"]})
            member["decision"] = decision
            member["decided_at_minute"] = now
            member["request_id"] = request_id
            member["station_id"] = str(payload.get("station_id", "parent"))
            self._swap_event_locked(
                "swap_invitation_responded", request_id, group_id=group_id,
                session_id=group["session_id"], student_id=student_id,
                decision=decision)

            outcome = "pending"
            if decision == "rejected":
                self._swap_void_group_locked(group, now, "rejected",
                                             rejecter_student_id=student_id,
                                             request_id=request_id)
                outcome = "void_rejected"
            elif all(m["decision"] == "accepted" for m in group["members"]):
                self._swap_close_group_locked(group, now, request_id)
                outcome = "closed"
            self._write_unlocked()
            return {"ok": True, "outcome": outcome,
                    "group": self._swap_group_view_locked(group)}

    # ------------------------------------------------------------- enrollment hook

    def _swap_check_enrollment_locked(self, student_id: str,
                                      course_id: str) -> None:
        """Hook called before an ordinary enrollment is created.

        Ordinary enrollment may still enter classes with free seats, but
        while a swap campaign is open it must respect the participating
        classes' fixed capacities (whatever each pending invitation group
        later does) and the one-seat-per-student rule across them.
        """
        now = self.now_minute()
        session = self._swap_active_session_locked(now)
        if session is None or course_id not in session["classes"]:
            return
        self._swap_tick_locked(now)
        classes = session["classes"]
        for enrollment in self.state["billing_enrollments"].values():
            if str(enrollment["student_id"]) != student_id:
                continue
            other_course = str(enrollment["course_id"])
            if other_course not in classes:
                continue
            # Any seat period reaching now or later counts as held.
            if not any(end > now for start, end
                       in enrollment_validity_intervals(enrollment)):
                continue  # seat already handed over
            raise Conflict(
                "SWAP_ONE_SEAT_PER_STUDENT",
                f"student {student_id} already holds a seat in participating "
                f"class {other_course}; one student occupies at most one "
                "seat among the swap classes",
                {"student_id": student_id, "held_course_id": other_course,
                 "requested_course_id": course_id})
        capacity = int(classes[course_id])
        current = self._swap_occupancy_locked(course_id, now)
        future = self._swap_future_reserved_locked(session, course_id)
        if current + 1 > capacity or future + 1 > capacity:
            raise Conflict(
                "SWAP_CAPACITY_EXCEEDED",
                f"class {course_id} has no reservable seat: {current} of "
                f"{capacity} seats occupied now, {future} reserved at the "
                f"switch minute {session['switch_minute']}",
                {"course_id": course_id, "capacity": capacity,
                 "current_count": current, "reserved_at_switch": future})

    # ------------------------------------------------------------- events

    def swap_list_events(self, query: dict[str, str] | None = None) -> dict[str, Any]:
        query = query or {}
        kind = query.get("kind")
        session_id = query.get("session_id")
        with self.lock:
            events = list(self.state["swap_events"])
            if kind:
                events = [e for e in events if e.get("kind") == str(kind)]
            if session_id:
                events = [e for e in events
                          if e.get("session_id") == str(session_id)]
            events.sort(key=lambda e: int(e.get("seq", 0)))
            return {"ok": True, "events": copy.deepcopy(events)}
