"""Exact backtracking scheduler for jointly accepted instrument courses."""

from __future__ import annotations

from collections import Counter
from typing import Any

from .acoustic import AcousticModel, analyze_schedule
from .errors import ApiError
from .logistics import (EquipmentSearchLimitReached, assign_equipment,
                        equipment_availability, phase_mobile_type)
from .rational_utils import parse_int

MAX_SEARCH_NODES = 300_000


class SearchLimitReached(Exception):
    pass


def _phase(course: dict[str, Any], index: int) -> dict[str, Any]:
    phases = course.get("phases") or []
    if index < 0 or index >= len(phases):
        raise ApiError(400, "BAD_COURSE_PHASE",
                       f"course {course.get('id')} has no phase {index}")
    return phases[index]


def transition_minutes_between(state: dict[str, Any], course: dict[str, Any],
                              earlier_index: int, earlier_room_id: str,
                              later_room_id: str) -> int | None:
    """Minimum gap between two practice phases when rooms differ.

    Returns ``None`` when the earlier phase boundary does not declare a room
    transition allowed.  Same-room continuation always needs no travel gap.
    """
    if earlier_room_id == later_room_id:
        return 0
    earlier_phase = _phase(course, earlier_index)
    if not bool(earlier_phase.get("transition_allowed", False)):
        return None
    minutes = int(course.get("transition_minutes", 5))
    link = None
    for candidate in (
        (earlier_room_id, later_room_id),
        (later_room_id, earlier_room_id),
    ):
        link = AcousticModel(state).link_for(*candidate)
        if link is not None:
            break
    if link is not None:
        minutes = max(minutes, int(link.get("travel_minutes", 0) or 0))
    return max(0, minutes)


def build_fixed_segments(state: dict[str, Any], now: int) -> list[dict[str, Any]]:
    """Build immutable segments from confirmed actual practice records."""
    fixed: list[dict[str, Any]] = []
    for course in state.get("courses", {}).values():
        course_id = str(course["id"])
        actuals = state.get("phase_actuals", {}).get(course_id, {})
        for index_text, actual in actuals.items():
            index = int(index_text)
            phases = course.get("phases") or []
            if index >= len(phases):
                continue
            phase = phases[index]
            started_at = int(actual["started_at"])
            if actual.get("ended_at") is not None:
                end = int(actual["ended_at"])
            else:
                end = int(actual.get("expected_end", started_at + int(phase["duration_minutes"])))
            # Historical completed facts are retained in audit/violation
            # records but cannot constrain a future continuation.
            if end <= now:
                continue
            fixed.append({
                "segment_id": f"actual:{course_id}:{index}",
                "course_id": course_id,
                "phase_index": index,
                "room_id": str(actual["room_id"]),
                "start": started_at,
                "end": end,
                "duration": int(phase["duration_minutes"]),
                "source_level": int(course["max_source_level"]),
                "max_external_noise": int(phase["max_external_noise"]),
                "category": "actual",
                "fixed": True,
                "actual_id": actual.get("id"),
                "start_event_id": actual.get("start_event_id"),
                "transition_event_id": actual.get("transition_event_id"),
            })
    return fixed


def _room_domain(state: dict[str, Any], course: dict[str, Any]) -> list[dict[str, Any]]:
    rooms_by_id = state.get("rooms", {})
    result: list[dict[str, Any]] = []
    equipment = course.get("equipment_type")
    for room_id in course.get("reachable_room_ids", []):
        room = rooms_by_id.get(str(room_id))
        if room is None:
            continue
        if room.get("status", "active") != "active":
            continue
        room_equipment = list(room.get("equipment_types") or [])
        if room.get("equipment_type") and room["equipment_type"] not in room_equipment:
            room_equipment.append(str(room["equipment_type"]))
        if equipment and str(equipment) not in {str(x) for x in room_equipment}:
            continue
        result.append(room)
    return result


def _course_sequence_reasons(state: dict[str, Any], course: dict[str, Any],
                             candidate: dict[str, Any],
                             others: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    ci = candidate["phase_index"]
    for other in others:
        if other.get("course_id") != course["id"]:
            continue
        oi = int(other["phase_index"])
        if oi == ci:
            reasons.append({
                "code": "DUPLICATE_PHASE_ASSIGNMENT",
                "message": f"phase {ci} of {course['id']} already has a segment",
                "course_id": course["id"], "phase_index": ci,
            })
            continue
        if ci < oi:
            if candidate["end"] > other["start"]:
                reasons.append({
                    "code": "COURSE_PHASE_OVERLAP",
                    "message": f"phase {ci} overlaps later phase {oi}",
                    "course_id": course["id"], "phase_index": ci,
                })
            if oi == ci + 1:
                gap = transition_minutes_between(
                    state, course, ci, candidate["room_id"], other["room_id"])
                if gap is None:
                    reasons.append({
                        "code": "TRANSITION_BOUNDARY_NOT_ALLOWED",
                        "message": (f"course {course['id']} may not change room after "
                                    f"phase {ci}"),
                        "course_id": course["id"], "phase_index": ci,
                        "from_room_id": candidate["room_id"],
                        "to_room_id": other["room_id"],
                    })
                elif candidate["end"] + gap > other["start"]:
                    reasons.append({
                        "code": "TRANSITION_TOO_SHORT",
                        "message": (f"need {gap} minutes between phases {ci} and {oi}; "
                                    f"only {other['start'] - candidate['end']} remain"),
                        "course_id": course["id"], "phase_index": ci,
                        "required_gap_minutes": gap,
                        "available_gap_minutes": other["start"] - candidate["end"],
                    })
        else:
            if other["end"] > candidate["start"]:
                reasons.append({
                    "code": "COURSE_PHASE_OVERLAP",
                    "message": f"phase {ci} overlaps earlier phase {oi}",
                    "course_id": course["id"], "phase_index": ci,
                })
            if ci == oi + 1:
                gap = transition_minutes_between(
                    state, course, oi, other["room_id"], candidate["room_id"])
                if gap is None:
                    reasons.append({
                        "code": "TRANSITION_BOUNDARY_NOT_ALLOWED",
                        "message": (f"course {course['id']} may not change room after "
                                    f"phase {oi}"),
                        "course_id": course["id"], "phase_index": oi,
                        "from_room_id": other["room_id"],
                        "to_room_id": candidate["room_id"],
                    })
                elif other["end"] + gap > candidate["start"]:
                    reasons.append({
                        "code": "TRANSITION_TOO_SHORT",
                        "message": (f"need {gap} minutes between phases {oi} and {ci}; "
                                    f"only {candidate['start'] - other['end']} remain"),
                        "course_id": course["id"], "phase_index": oi,
                        "required_gap_minutes": gap,
                        "available_gap_minutes": candidate["start"] - other["end"],
                    })
    return reasons


class _Variable:
    def __init__(self, course: dict[str, Any], phase_index: int,
                 rooms: list[dict[str, Any]], earliest: int, latest: int):
        self.course = course
        self.phase_index = phase_index
        self.phase = course["phases"][phase_index]
        self.rooms = rooms
        self.earliest = earliest
        self.latest = latest
        self.var_id = f"{course['id']}:{phase_index}"
        self.order = (int(course.get("window_start", 0)), phase_index, str(course["id"]))
        self.candidates = self._build_candidates()

    def _build_candidates(self) -> list[dict[str, Any]]:
        duration = int(self.phase["duration_minutes"])
        candidates: list[dict[str, Any]] = []
        for room in self.rooms:
            for start in range(self.earliest, self.latest + 1):
                candidates.append({
                    "segment_id": f"candidate:{self.var_id}:{room['id']}:{start}",
                    "course_id": str(self.course["id"]),
                    "phase_index": self.phase_index,
                    "room_id": str(room["id"]),
                    "start": start,
                    "end": start + duration,
                    "duration": duration,
                    "source_level": int(self.course["max_source_level"]),
                    "max_external_noise": int(self.phase["max_external_noise"]),
                    "category": "planned",
                    "fixed": False,
                    "room_name": room.get("name", room["id"]),
                    "course_name": self.course.get("name", self.course["id"]),
                })
        # Time first, then room id gives stable, earliest-friendly search.
        candidates.sort(key=lambda c: (c["start"], c["room_id"], c["phase_index"]))
        return candidates


def _check_candidate(state: dict[str, Any], model: AcousticModel,
                     variable: _Variable, candidate: dict[str, Any],
                     assignment: dict[str, dict[str, Any]],
                     fixed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    reasons = _course_sequence_reasons(
        state, variable.course, candidate, fixed + list(assignment.values()))
    if reasons:
        return reasons
    analysis = analyze_schedule(
        fixed, list(assignment.values()) + [candidate], model,
        extra_boundaries=model.timeline_boundaries())
    for conflict in analysis["room_conflicts"]:
        reasons.append({
            "code": "ROOM_OCCUPIED",
            "message": (f"room {conflict['room_id']} is occupied "
                         f"[{conflict['start']},{conflict['end']})"),
            **conflict,
        })
    for violation in analysis["new_violations"]:
        code = violation["kind"]
        reasons.append({
            "code": code,
            "message": (f"noise {violation['load']} exceeds tolerance "
                        f"{violation['tolerance']} in {violation['receiver_room_id']} "
                        f"[{violation['start']},{violation['end']})"),
            "course_id": violation["course_id"],
            "phase_index": violation["phase_index"],
            "room_id": violation["receiver_room_id"],
            "start": violation["start"],
            "end": violation["end"],
            "load": violation["load"],
            "tolerance": violation["tolerance"],
            "excess": violation["excess"],
            "contributions": violation.get("contributions", []),
        })
    return reasons


def _static_reasons(state: dict[str, Any], now: int) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    available_units, excluded_units = equipment_availability(state, now)
    available_types = {str(u["equipment_type"]) for u in available_units}
    for course in state.get("courses", {}).values():
        if course.get("status") != "accepted" or course.get("runtime_state") == "ended":
            continue
        actuals = state.get("phase_actuals", {}).get(str(course["id"]), {})
        rooms = _room_domain(state, course)
        for index, phase in enumerate(course.get("phases") or []):
            if str(index) in actuals:
                continue
            mobile_need = phase_mobile_type(phase)
            if mobile_need and mobile_need not in available_types:
                reasons.append({
                    "code": "NO_USABLE_MOBILE_EQUIPMENT",
                    "message": (f"course {course['id']} phase {index} needs a mobile "
                                f"{mobile_need!r} unit but none is available for "
                                f"planning (fixed room equipment cannot substitute)"),
                    "course_id": course["id"], "phase_index": index,
                    "mobile_equipment_type": mobile_need,
                    "excluded_equipment": [e for e in excluded_units
                                           if e["equipment_type"] == mobile_need],
                })
                continue
            if not rooms:
                reasons.append({
                    "code": "NO_ALLOWED_EQUIPMENT_ROOM",
                    "message": (f"course {course['id']} has no reachable active room "
                                f"with equipment {course.get('equipment_type')!r}"),
                    "course_id": course["id"], "phase_index": index,
                    "equipment_type": course.get("equipment_type"),
                    "reachable_room_ids": course.get("reachable_room_ids", []),
                })
                continue
            remaining = sum(int(p["duration_minutes"]) for p in course["phases"][index:])
            earliest = max(int(course["window_start"]), now)
            latest = int(course["window_end"]) - remaining
            if latest < earliest:
                reasons.append({
                    "code": "WINDOW_TOO_SHORT",
                    "message": (f"course {course['id']} phase {index} needs {remaining} "
                                f"continuous minutes but window remaining is "
                                f"{int(course['window_end']) - earliest}"),
                    "course_id": course["id"], "phase_index": index,
                    "window_start": course["window_start"],
                    "window_end": course["window_end"],
                    "earliest": earliest,
                    "latest_start": latest,
                    "required_minutes": remaining,
                })
    return reasons


def _explain_dead_end(state: dict[str, Any], model: AcousticModel,
                      variable: _Variable, assignment: dict[str, dict[str, Any]],
                      fixed: list[dict[str, Any]]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    examples: list[dict[str, Any]] = []
    for candidate in variable.candidates:
        reasons = _check_candidate(state, model, variable, candidate, assignment, fixed)
        if not reasons:
            return {"variable": variable.var_id, "reason_counts": {}, "examples": []}
        for reason in reasons:
            counts[reason["code"]] += 1
            if len(examples) < 8:
                examples.append({
                    "candidate_start": candidate["start"],
                    "room_id": candidate["room_id"],
                    "reason": reason,
                })
    return {
        "variable": variable.var_id,
        "course_id": variable.course["id"],
        "phase_index": variable.phase_index,
        "candidate_count": len(variable.candidates),
        "reason_counts": dict(counts),
        "examples": examples,
    }


def build_relocation_advice(state: dict[str, Any], now: int,
                            fixed: list[dict[str, Any]],
                            solution_by_key: dict[tuple[str, int], dict[str, Any]] | None = None
                            ) -> list[dict[str, Any]]:
    model = AcousticModel(state)
    existing = analyze_schedule(fixed, [], model)["existing_violations"]
    violations_by_key: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for violation in existing:
        if int(violation["end"]) <= now:
            continue
        key = (str(violation["course_id"]), int(violation["phase_index"]))
        violations_by_key.setdefault(key, []).append(violation)

    advice: list[dict[str, Any]] = []
    for segment in fixed:
        course = state["courses"].get(str(segment["course_id"]))
        if course is None:
            continue
        i = int(segment["phase_index"])
        phases = course.get("phases") or []
        if i + 1 >= len(phases):
            continue
        next_phase = phases[i + 1]
        boundary_allowed = bool(phases[i].get("transition_allowed", False))
        rooms = _room_domain(state, course)
        alternative_rooms = [r for r in rooms if str(r["id"]) != segment["room_id"]]
        next_assignment = (solution_by_key or {}).get((course["id"], i + 1))
        violations = violations_by_key.get((course["id"], i), [])
        move_gap = int(course.get("transition_minutes", 5)) if alternative_rooms else 0
        earliest_next = segment["end"] + (move_gap if boundary_allowed and alternative_rooms else 0)

        required = False
        advisory_only = False
        blocked_by_boundary = False
        action_type = "BOUNDARY_OPTION"
        message = "Next phase can use the same room or an allowed reachable room."
        if next_assignment is not None and next_assignment["room_id"] != segment["room_id"]:
            required = True
            action_type = "MOVE_NEXT_PHASE_IN_EXECUTABLE_PLAN"
            message = "The executable continuation moves this course at the declared boundary."
        elif violations:
            action_type = "CURRENT_PHASE_NOISE_VIOLATION"
            message = "The confirmed current practice is outside the new acoustic tolerance."
            if solution_by_key is not None:
                advisory_only = True
                if boundary_allowed and alternative_rooms:
                    message += (" The generated continuation schedules the next phase in a "
                                "compliant slot; moving at this boundary remains an option.")
                else:
                    message += " The current boundary does not permit a room change."
            elif boundary_allowed and alternative_rooms:
                required = True
                action_type = "MOVE_NEXT_PHASE_REQUIRED_FOR_FEASIBILITY"
                message += " No feasible continuation exists in the current room; move its next phase at this boundary."
            elif not boundary_allowed:
                blocked_by_boundary = True
                action_type = "WAIT_FOR_ALLOWED_TRANSITION_BOUNDARY"
                message += " The current boundary does not permit a room change; use the next declared allowed boundary."
            elif not alternative_rooms:
                blocked_by_boundary = True
                action_type = "NO_ALTERNATIVE_REACHABLE_ROOM"
                message += " There is no other reachable equipment-compatible room."

        later_allowed = None
        for j in range(i, len(phases) - 1):
            if bool(phases[j].get("transition_allowed", False)):
                later_allowed = j
                break

        advice.append({
            "course_id": course["id"],
            "course_name": course.get("name", course["id"]),
            "current_phase_index": i,
            "current_room_id": segment["room_id"],
            "current_segment_start": segment["start"],
            "current_segment_end": segment["end"],
            "next_phase_index": i + 1,
            "next_phase_duration_minutes": int(next_phase["duration_minutes"]),
            "boundary_transition_allowed": boundary_allowed,
            "next_allowed_boundary_phase_index": later_allowed,
            "required_transition_minutes": int(course.get("transition_minutes", 5)),
            "earliest_next_start": earliest_next,
            "candidate_room_ids": [str(r["id"]) for r in rooms],
            "alternative_room_ids": [str(r["id"]) for r in alternative_rooms],
            "planned_next_room_id": (next_assignment or {}).get("room_id"),
            "planned_next_start": (next_assignment or {}).get("start"),
            "required": required,
            "advisory_only": advisory_only,
            "blocked_by_boundary": blocked_by_boundary,
            "action_type": action_type,
            "reason_code": action_type,
            "message": message,
            "violation_periods": violations,
        })

    # A violating course may have a fixed segment whose phase index is not the
    # last fixed segment in the chronological chain; de-duplicate by course
    # and current phase key while preserving the most urgent record.
    deduped: dict[tuple[str, int], dict[str, Any]] = {}
    for item in advice:
        key = (item["course_id"], item["current_phase_index"])
        if key not in deduped or (item["required"] and not deduped[key]["required"]):
            deduped[key] = item
    return sorted(deduped.values(), key=lambda x: (x["current_segment_end"], x["course_id"]))


def solve_schedule(state: dict[str, Any], now: int) -> dict[str, Any]:
    """Solve all accepted courses together.

    Returns a dictionary with ``status`` equal to ``executable`` or
    ``infeasible``.  Actual confirmed segments are immutable anchors.
    """
    now = parse_int(now, "now", minimum=0)
    model = AcousticModel(state)
    fixed = build_fixed_segments(state, now)
    existing_check = analyze_schedule(fixed, [], model, extra_boundaries=model.timeline_boundaries())
    existing_violations = existing_check["existing_violations"]

    variables: list[_Variable] = []
    static_reasons = _static_reasons(state, now)
    for course in state.get("courses", {}).values():
        if course.get("status") != "accepted" or course.get("runtime_state") == "ended":
            continue
        actuals = state.get("phase_actuals", {}).get(str(course["id"]), {})
        rooms = _room_domain(state, course)
        remaining_phases = course.get("phases") or []
        for index, phase in enumerate(remaining_phases):
            if str(index) in actuals:
                continue
            remaining_duration = sum(int(p["duration_minutes"]) for p in remaining_phases[index:])
            earliest = max(int(course["window_start"]), now)
            latest = int(course["window_end"]) - remaining_duration
            if latest < earliest or not rooms:
                # Static reasons already explain these variables.
                continue
            variables.append(_Variable(course, index, rooms, earliest, latest))

    # A required phase with no room or no possible minute range means the
    # joint problem is infeasible; never silently omit that accepted course.
    if static_reasons:
        advice = build_relocation_advice(state, now, fixed, None)
        return {
            "status": "infeasible",
            "now": now,
            "search_nodes": 0,
            "search_exhausted": True,
            "reasons": static_reasons,
            "static_reasons": static_reasons,
            "dead_end_diagnostics": [],
            "equipment_diagnostics": [],
            "existing_violations": existing_violations,
            "relocation_advice": advice,
            "required_relocations": [a for a in advice if a["required"]],
        }

    assignment: dict[str, dict[str, Any]] = {}
    dead_ends: list[dict[str, Any]] = []
    equipment_dead_ends: list[dict[str, Any]] = []
    nodes = 0

    equipment_variables = [v for v in variables if phase_mobile_type(v.phase)]
    needs_equipment = bool(equipment_variables)

    def build_demands(solution_assignment: dict[str, dict[str, Any]]
                      ) -> list[dict[str, Any]]:
        demands: list[dict[str, Any]] = []
        for variable in equipment_variables:
            candidate = solution_assignment[variable.var_id]
            demands.append({
                "course_id": str(variable.course["id"]),
                "phase_index": variable.phase_index,
                "equipment_type": phase_mobile_type(variable.phase),
                "room_id": str(candidate["room_id"]),
                "start": int(candidate["start"]),
                "end": int(candidate["end"]),
            })
        return demands

    if not variables:
        solution: dict[str, Any] = {"room_assignment": {},
                                    "equipment_assignments": [], "deliveries": []}
    else:
        def dfs() -> dict[str, Any] | None:
            nonlocal nodes
            nodes += 1
            if nodes > MAX_SEARCH_NODES:
                raise SearchLimitReached(f"search exceeded {MAX_SEARCH_NODES} nodes")
            if len(assignment) == len(variables):
                if not needs_equipment:
                    return {"room_assignment": dict(assignment),
                            "equipment_assignments": [], "deliveries": []}
                # A room/time solution is only executable when the physical
                # equipment chain (uses + deliveries) also closes.  Otherwise
                # keep backtracking instead of declaring the joint problem
                # infeasible on the basis of one acoustically valid layout.
                try:
                    eq_assignments, eq_deliveries, diagnostics = assign_equipment(
                        state, now, build_demands(assignment))
                except EquipmentSearchLimitReached as exc:
                    raise SearchLimitReached(str(exc)) from exc
                if eq_assignments is None:
                    if len(equipment_dead_ends) < 8:
                        equipment_dead_ends.append(diagnostics)
                    return None
                return {"room_assignment": dict(assignment),
                        "equipment_assignments": eq_assignments,
                        "deliveries": eq_deliveries}

            choices: list[tuple[int, _Variable, list[dict[str, Any]]]] = []
            for variable in variables:
                if variable.var_id in assignment:
                    continue
                viable: list[dict[str, Any]] = []
                for candidate in variable.candidates:
                    if not _check_candidate(state, model, variable, candidate, assignment, fixed):
                        viable.append(candidate)
                choices.append((len(viable), variable, viable))

            choices.sort(key=lambda item: (item[0], item[1].order))
            count, variable, viable = choices[0]
            if count == 0:
                dead_ends.append(_explain_dead_end(state, model, variable, assignment, fixed))
                return None

            for candidate in viable:
                assignment[variable.var_id] = candidate
                result = dfs()
                if result is not None:
                    return result
                assignment.pop(variable.var_id, None)
            return None

        try:
            solution = dfs()
        except SearchLimitReached as exc:
            advice = build_relocation_advice(state, now, fixed, None)
            return {
                "status": "infeasible",
                "now": now,
                "search_nodes": nodes,
                # The node budget ran out: unsolvability is NOT proven.
                "search_exhausted": False,
                "reasons": [{
                    "code": "SEARCH_LIMIT_REACHED",
                    "message": str(exc),
                    "details": {"max_nodes": MAX_SEARCH_NODES},
                }],
                "static_reasons": static_reasons,
                "dead_end_diagnostics": dead_ends[-5:],
                "equipment_diagnostics": equipment_dead_ends[-3:],
                "existing_violations": existing_violations,
                "relocation_advice": advice,
                "required_relocations": [a for a in advice if a["required"]],
            }

    if solution is None:
        reason_map: dict[str, dict[str, Any]] = {}
        for reason in static_reasons:
            reason_map[reason["code"] + ":" + str(reason.get("course_id")) + ":" + str(reason.get("phase_index"))] = reason
        for dead_end in dead_ends[-10:]:
            for code, count in dead_end["reason_counts"].items():
                key = f"{code}:{dead_end['course_id']}:{dead_end['phase_index']}"
                reason_map.setdefault(key, {
                    "code": code,
                    "message": (f"joint search blocked for {dead_end['variable']}: "
                                f"{count} candidate(s) failed"),
                    "course_id": dead_end["course_id"],
                    "phase_index": dead_end["phase_index"],
                    "candidate_count": dead_end["candidate_count"],
                    "reason_counts": dead_end["reason_counts"],
                    "examples": dead_end["examples"][:3],
                })
        # If no diagnostic was collected but search exhausted, provide a generic
        # joint-constraint reason rather than an empty failure.
        reasons = list(reason_map.values())
        if equipment_dead_ends:
            blocked = []
            for diagnostics in equipment_dead_ends[-3:]:
                demand = diagnostics.get("blocked_demand") or {}
                blocked.append({
                    "course_id": demand.get("course_id"),
                    "phase_index": demand.get("phase_index"),
                    "mobile_equipment_type": demand.get("equipment_type"),
                    "room_id": demand.get("room_id"),
                    "start": demand.get("start"),
                    "end": demand.get("end"),
                    "unit_failures": diagnostics.get("unit_failures", [])[:5],
                    "excluded_equipment": diagnostics.get("excluded_equipment", []),
                })
            reasons.append({
                "code": "EQUIPMENT_ASSIGNMENT_FAILED",
                "message": ("acoustically feasible room schedules exist, but no "
                            "physical mobile-equipment chain (uses plus deliveries) "
                            "covers the blocked stage(s)"),
                "blocked_demands": blocked,
            })
        if not reasons:
            reasons.append({
                "code": "NO_JOINT_FEASIBLE_SCHEDULE",
                "message": "No combination of rooms and minute slots satisfies all courses and noise limits.",
            })
        advice = build_relocation_advice(state, now, fixed, None)
        return {
            "status": "infeasible",
            "now": now,
            "search_nodes": nodes if variables else 0,
            # The search space was fully explored: unsolvability is proven.
            "search_exhausted": True,
            "reasons": reasons,
            "static_reasons": static_reasons,
            "dead_end_diagnostics": dead_ends[-5:],
            "equipment_diagnostics": equipment_dead_ends[-3:],
            "existing_violations": existing_violations,
            "relocation_advice": advice,
            "required_relocations": [a for a in advice if a["required"]],
        }

    room_solution = solution["room_assignment"]
    planned_segments = list(room_solution.values())
    final_check = analyze_schedule(
        fixed, planned_segments, model, extra_boundaries=model.timeline_boundaries())
    if not final_check["ok"]:
        # The search only accepts candidates through the same checker; this is a
        # defensive invariant failure rather than a silently invalid plan.
        raise ApiError(500, "SCHEDULER_INVARIANT_FAILED",
                      "scheduler produced a schedule that failed final validation",
                      {"new_violations": final_check["new_violations"],
                       "room_conflicts": final_check["room_conflicts"]})

    solution_by_key = {
        (str(cand["course_id"]), int(cand["phase_index"])): cand
        for cand in planned_segments
    }
    advice = build_relocation_advice(state, now, fixed, solution_by_key)

    assignments: list[dict[str, Any]] = []
    for segment in fixed:
        course = state["courses"].get(segment["course_id"], {})
        actual = state.get("phase_actuals", {}).get(segment["course_id"], {}).get(str(segment["phase_index"]), {})
        assignments.append({
            "assignment_id": segment["segment_id"],
            "course_id": segment["course_id"],
            "course_name": course.get("name", segment["course_id"]),
            "phase_index": segment["phase_index"],
            "phase_duration_minutes": segment["duration"],
            "room_id": segment["room_id"],
            "room_name": state.get("rooms", {}).get(segment["room_id"], {}).get("name", segment["room_id"]),
            "start": segment["start"],
            "end": segment["end"],
            "source_level": segment["source_level"],
            "max_external_noise": segment["max_external_noise"],
            "state": "actual",
            "confirmed": True,
            "actual_record_id": actual.get("id"),
            "station_id": actual.get("station_id"),
        })

    equipment_by_key = {
        (str(item["course_id"]), int(item["phase_index"])): str(item["equipment_id"])
        for item in solution["equipment_assignments"]
    }

    for variable in variables:
        candidate = room_solution[variable.var_id]
        assignment_id = f"ASG-{len(assignments) + 1:04d}-{variable.var_id.replace(':', '-')}"
        course = variable.course
        previous_index = variable.phase_index - 1
        previous = solution_by_key.get((course["id"], previous_index))
        if previous is None:
            previous_fixed = next(
                (s for s in fixed if s["course_id"] == course["id"]
                 and s["phase_index"] == previous_index), None)
            previous = previous_fixed
        required_gap = 0
        actual_gap = 0
        if previous is not None:
            required_gap = transition_minutes_between(
                state, course, previous_index, previous["room_id"], candidate["room_id"]) or 0
            actual_gap = int(candidate["start"]) - int(previous["end"])
        mobile_need = phase_mobile_type(variable.phase)
        assignments.append({
            "assignment_id": assignment_id,
            "course_id": course["id"],
            "course_name": course.get("name", course["id"]),
            "phase_index": variable.phase_index,
            "phase_duration_minutes": variable.phase["duration_minutes"],
            "room_id": candidate["room_id"],
            "room_name": candidate.get("room_name", candidate["room_id"]),
            "start": candidate["start"],
            "end": candidate["end"],
            "source_level": candidate["source_level"],
            "max_external_noise": candidate["max_external_noise"],
            "state": "planned",
            "confirmed": False,
            "transition_required_minutes": required_gap,
            "transition_scheduled_gap_minutes": actual_gap,
            "boundary_transition_allowed": bool(
                course["phases"][variable.phase_index - 1].get("transition_allowed", False)
            ) if variable.phase_index > 0 else None,
            "mobile_equipment_type": mobile_need,
            "equipment_id": equipment_by_key.get((course["id"], variable.phase_index)),
        })

    assignments.sort(key=lambda a: (int(a["start"]), str(a["course_id"]), int(a["phase_index"])))

    # In-progress actual uses keep their confirmed unit so the plan output
    # shows the full equipment picture alongside the new planned assignments.
    equipment_assignments: list[dict[str, Any]] = []
    for course_id, actuals in state.get("phase_actuals", {}).items():
        course = state.get("courses", {}).get(str(course_id), {})
        phases = course.get("phases") or []
        for index_text, actual in actuals.items():
            if not actual.get("equipment_id") or actual.get("ended_at") is not None:
                continue
            index = int(index_text)
            phase = phases[index] if 0 <= index < len(phases) else {}
            equipment_assignments.append({
                "course_id": str(course_id),
                "phase_index": index,
                "equipment_id": str(actual["equipment_id"]),
                "equipment_type": phase_mobile_type(phase),
                "room_id": str(actual["room_id"]),
                "start": int(actual["started_at"]),
                "end": int(actual.get("expected_end", actual["started_at"])),
                "state": "actual",
            })
    for item in solution["equipment_assignments"]:
        equipment_assignments.append({
            "course_id": str(item["course_id"]),
            "phase_index": int(item["phase_index"]),
            "equipment_id": str(item["equipment_id"]),
            "equipment_type": item.get("equipment_type"),
            "room_id": str(item["room_id"]),
            "start": int(item["start"]),
            "end": int(item["end"]),
            "state": "planned",
        })
    equipment_assignments.sort(key=lambda e: (int(e["start"]), str(e["course_id"]),
                                              int(e["phase_index"])))

    return {
        "status": "executable",
        "now": now,
        "search_nodes": nodes,
        "assignments": assignments,
        "equipment_assignments": equipment_assignments,
        # Planned delivery legs between consecutive uses of one unit.  The
        # service turns them into persistently numbered delivery orders.
        "deliveries": solution["deliveries"],
        "noise_check": {
            "ok": True,
            "existing_violations": final_check["existing_violations"],
            "new_violations": [],
            "room_conflicts": [],
        },
        "existing_violations": final_check["existing_violations"],
        "relocation_advice": advice,
        "required_relocations": [a for a in advice if a["required"]],
        "reasons": [],
    }
