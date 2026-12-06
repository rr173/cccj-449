"""Mobile equipment logistics: movable instruments, transport routes, deliveries.

This module adds the movable-equipment business (e.g. digital pianos carried
between classrooms) on top of the acoustic room scheduler:

* **Equipment units** have a unique id, a type and an initial (home) room.
  Their runtime state (idle in a room / in transit / in use) is a fact
  registered by on-site confirmations, never rewritten by planning.
* **Transport routes** are directed room pairs with integer minutes.  A
  cross-room move without a registered directed route is not plannable.
* **Phase demands**: a course phase may declare ``mobile_equipment_type``.
  Such a demand is satisfied only by a physical unit; a room's fixed
  equipment list never substitutes for it.
* **Deliveries** chain one unit's consecutive uses: the unit must be able to
  reach the next use room by the use start, either by waiting in place or by
  one direct registered transport leg.  During a planned use or transport leg
  the unit cannot be assigned anything else, and every later segment
  continues from the room where the previous segment ended.

All times are integer minutes on half-open intervals ``[start, end)``.
"""

from __future__ import annotations

from typing import Any

from .rational_utils import parse_int

# Per-solve backtracking budget for the equipment assignment sub-search.  When
# it is spent the joint search reports SEARCH_LIMIT_REACHED (unproven), which
# is kept distinct from an exhausted, proven-infeasible search.
EQUIPMENT_SEARCH_NODE_LIMIT = 20_000


class EquipmentSearchLimitReached(Exception):
    """The equipment assignment sub-search spent its node budget."""


def phase_mobile_type(phase: dict[str, Any]) -> str | None:
    """The mobile equipment type a phase demands, or ``None``."""
    value = phase.get("mobile_equipment_type")
    if value is None or value == "":
        return None
    return str(value)


def route_key(from_room_id: str, to_room_id: str) -> str:
    return f"{from_room_id}->{to_room_id}"


def transport_minutes(state: dict[str, Any], from_room_id: str,
                      to_room_id: str) -> int | None:
    """Registered directed transport minutes, or ``None`` when unavailable."""
    route = state.get("transport_routes", {}).get(route_key(from_room_id, to_room_id))
    if route is None:
        return None
    return int(route["minutes"])


def equipment_availability(state: dict[str, Any], now: int
                           ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split equipment units into plannable availability and exclusions.

    A unit is plannable from its current facts:

    * idle in a room: available there from ``now``;
    * in transit on a dispatched delivery whose planned arrival is still in
      the future: available at the original destination from that planned
      arrival (plans may count on not-yet-due estimated arrivals);
    * in use with an expected practice end still in the future: available at
      the use room from that expected end.

    A unit whose estimated arrival or estimated practice end has already
    passed without the sign-off / end confirmation is *overdue* and excluded
    from new plans until the fact is registered.
    """
    deliveries = state.get("deliveries", {})
    available: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for equipment in state.get("equipment", {}).values():
        equipment_id = str(equipment["id"])
        equipment_type = str(equipment.get("type"))
        status = str(equipment.get("status", "idle"))
        base = {"equipment_id": equipment_id, "equipment_type": equipment_type,
                "status": status}
        if status == "idle":
            available.append({
                **base,
                "room_id": str(equipment.get("location_room_id")),
                "free_at": max(int(now), int(equipment.get("last_action_minute", now))),
            })
        elif status == "in_transit":
            delivery = deliveries.get(str(equipment.get("current_delivery_id")))
            if delivery is None:
                excluded.append({**base, "reason_code": "DELIVERY_RECORD_MISSING"})
                continue
            planned_arrival = int(delivery["planned_arrival"])
            if now < planned_arrival:
                available.append({
                    **base,
                    "room_id": str(delivery["to_room_id"]),
                    "free_at": planned_arrival,
                    "via_delivery_id": str(delivery["id"]),
                })
            else:
                excluded.append({
                    **base,
                    "reason_code": "DELIVERY_SIGN_OVERDUE",
                    "delivery_id": str(delivery["id"]),
                    "planned_arrival": planned_arrival,
                    "to_room_id": str(delivery["to_room_id"]),
                    "message": (f"equipment {equipment_id} was due to be signed by "
                                f"{planned_arrival} on delivery {delivery['id']}"),
                })
        elif status == "in_use":
            use = equipment.get("use") or {}
            expected_end = int(use.get("expected_end", now))
            if now < expected_end:
                available.append({
                    **base,
                    "room_id": str(use.get("room_id")),
                    "free_at": expected_end,
                    "in_use_by": {"course_id": use.get("course_id"),
                                  "phase_index": use.get("phase_index")},
                })
            else:
                excluded.append({
                    **base,
                    "reason_code": "USE_END_OVERDUE",
                    "course_id": use.get("course_id"),
                    "phase_index": use.get("phase_index"),
                    "expected_end": expected_end,
                    "room_id": use.get("room_id"),
                    "message": (f"equipment {equipment_id} was due to be released at "
                                f"{expected_end} by course {use.get('course_id')}"),
                })
        else:
            excluded.append({**base, "reason_code": "UNKNOWN_STATUS"})
    available.sort(key=lambda u: (int(u["free_at"]), str(u["equipment_id"])))
    return available, excluded


def assign_equipment(state: dict[str, Any], now: int,
                     demands: list[dict[str, Any]]
                     ) -> tuple[list[dict[str, Any]] | None,
                                list[dict[str, Any]] | None,
                                dict[str, Any] | None]:
    """Assign one physical unit to every demand and chain the deliveries.

    ``demands`` items carry ``course_id``, ``phase_index``, ``equipment_type``,
    ``room_id``, ``start`` and ``end``.  On success returns
    ``(assignments, deliveries, None)`` where each assignment is the demand
    enriched with ``equipment_id`` and each delivery is a planned leg with
    ``planned_departure``/``planned_arrival``.  On failure returns
    ``(None, None, diagnostics)`` naming the blocked demand and the per-unit
    failure causes.  Raises :class:`EquipmentSearchLimitReached` when the
    backtracking budget is spent (unproven, not infeasible).
    """
    available, excluded = equipment_availability(state, now)
    routes = {
        (str(route["from_room_id"]), str(route["to_room_id"])): int(route["minutes"])
        for route in state.get("transport_routes", {}).values()
    }
    units: dict[str, dict[str, Any]] = {
        str(unit["equipment_id"]): dict(unit) for unit in available
    }
    ordered = sorted(
        (dict(d) for d in demands),
        key=lambda d: (int(d["start"]), str(d["course_id"]), int(d["phase_index"])),
    )
    nodes = 0
    deepest: dict[str, Any] = {"index": -1, "demand": None, "failures": []}

    def recurse(index: int) -> dict[int, tuple[str, dict[str, Any] | None]] | None:
        nonlocal nodes
        nodes += 1
        if nodes > EQUIPMENT_SEARCH_NODE_LIMIT:
            raise EquipmentSearchLimitReached(
                f"equipment assignment search exceeded {EQUIPMENT_SEARCH_NODE_LIMIT} nodes")
        if index == len(ordered):
            return {}
        demand = ordered[index]
        options: list[tuple[int, str, dict[str, Any] | None]] = []
        failures: list[dict[str, Any]] = []
        type_found = False
        for unit_id in sorted(units):
            unit = units[unit_id]
            if unit["equipment_type"] != demand["equipment_type"]:
                continue
            type_found = True
            room_id = str(unit["room_id"])
            free_at = int(unit["free_at"])
            if room_id == demand["room_id"]:
                if free_at <= int(demand["start"]):
                    options.append((free_at, unit_id, None))
                else:
                    failures.append({
                        "equipment_id": unit_id,
                        "code": "EQUIPMENT_BUSY",
                        "message": (f"unit {unit_id} is committed in {room_id} until "
                                    f"{free_at}, demand starts {demand['start']}"),
                        "free_at": free_at,
                        "needed_by": int(demand["start"]),
                    })
                continue
            minutes = routes.get((room_id, str(demand["room_id"])))
            if minutes is None:
                failures.append({
                    "equipment_id": unit_id,
                    "code": "NO_TRANSPORT_ROUTE",
                    "message": (f"no registered transport route {room_id} -> "
                                f"{demand['room_id']} for unit {unit_id}"),
                    "from_room_id": room_id,
                    "to_room_id": str(demand["room_id"]),
                })
            elif free_at + minutes > int(demand["start"]):
                failures.append({
                    "equipment_id": unit_id,
                    "code": "TRANSPORT_TOO_LATE",
                    "message": (f"unit {unit_id} free at {free_at} in {room_id} plus "
                                f"{minutes} transport minutes misses start "
                                f"{demand['start']}"),
                    "from_room_id": room_id,
                    "to_room_id": str(demand["room_id"]),
                    "free_at": free_at,
                    "transport_minutes": minutes,
                    "earliest_arrival": free_at + minutes,
                    "needed_by": int(demand["start"]),
                })
            else:
                departure = max(free_at, int(demand["start"]) - minutes)
                options.append((free_at, unit_id, {
                    "equipment_id": unit_id,
                    "from_room_id": room_id,
                    "to_room_id": str(demand["room_id"]),
                    "planned_departure": departure,
                    "planned_arrival": departure + minutes,
                    "transport_minutes": minutes,
                }))
        if not type_found:
            failures.append({
                "code": "NO_UNIT_OF_TYPE",
                "message": (f"no plannable unit of type "
                            f"{demand['equipment_type']!r} exists"),
                "equipment_type": demand["equipment_type"],
            })
        # Earliest-free first keeps later flexibility; ids make it stable.
        options.sort(key=lambda item: (item[0], item[1]))
        for _free_at, unit_id, leg in options:
            saved = dict(units[unit_id])
            units[unit_id]["room_id"] = str(demand["room_id"])
            units[unit_id]["free_at"] = int(demand["end"])
            placement = recurse(index + 1)
            if placement is not None:
                placement[index] = (unit_id, leg)
                return placement
            units[unit_id].update(saved)
        if index > deepest["index"]:
            deepest["index"] = index
            deepest["demand"] = demand
            deepest["failures"] = failures
        return None

    placement = recurse(0) if ordered else {}
    if placement is None:
        diagnostics = {
            "blocked_demand": deepest["demand"],
            "unit_failures": deepest["failures"],
            "excluded_equipment": excluded,
            "searched_nodes": nodes,
        }
        return None, None, diagnostics

    assignments: list[dict[str, Any]] = []
    deliveries: list[dict[str, Any]] = []
    for index, demand in enumerate(ordered):
        unit_id, leg = placement[index]
        assignment = dict(demand)
        assignment["equipment_id"] = unit_id
        assignments.append(assignment)
        if leg is not None:
            delivery = dict(leg)
            delivery["serve_course_id"] = demand["course_id"]
            delivery["serve_phase_index"] = int(demand["phase_index"])
            deliveries.append(delivery)
    deliveries.sort(key=lambda d: (int(d["planned_departure"]), str(d["equipment_id"])))
    return assignments, deliveries, None


def normalize_equipment_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize an equipment registration payload."""
    equipment_id = payload.get("id", payload.get("equipment_id"))
    if not equipment_id:
        from .errors import BadRequest
        raise BadRequest("equipment id is required")
    equipment_type = payload.get("type", payload.get("equipment_type",
                                                     payload.get("device_type")))
    if not equipment_type:
        from .errors import BadRequest
        raise BadRequest("equipment type is required")
    room_id = payload.get("initial_room_id", payload.get("home_room_id",
                                                         payload.get("room_id")))
    if not room_id:
        from .errors import BadRequest
        raise BadRequest("initial_room_id (home room) is required")
    return {
        "id": str(equipment_id),
        "type": str(equipment_type),
        "initial_room_id": str(room_id),
        "note": payload.get("note", ""),
    }


def normalize_route_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a directed transport-route payload."""
    from .errors import BadRequest
    from_room = payload.get("from_room_id", payload.get("from",
                                                        payload.get("source_room_id")))
    to_room = payload.get("to_room_id", payload.get("to",
                                                    payload.get("target_room_id")))
    if not from_room or not to_room:
        raise BadRequest("from_room_id and to_room_id are required")
    if str(from_room) == str(to_room):
        raise BadRequest("a transport route must connect two different rooms")
    minutes = parse_int(payload.get("minutes", payload.get("transport_minutes",
                                                           payload.get("travel_minutes"))),
                        "minutes", minimum=0)
    return {
        "from_room_id": str(from_room),
        "to_room_id": str(to_room),
        "minutes": minutes,
        "note": payload.get("note", ""),
    }
