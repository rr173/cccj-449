"""Persistent, thread-safe application service for the local room model."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .acoustic import AcousticModel, evaluate_noise
from .billing import BILLING_STATE_KEYS, BillingMixin
from .errors import ApiError, BadRequest, Conflict, NotFound
from .rational_utils import canonical_fraction, parse_int
from .time_utils import parse_minute
from .scheduler import build_fixed_segments, solve_schedule


def first_value(mapping: dict[str, Any], keys: list[str] | tuple[str, ...],
                default: Any = None) -> Any:
    """Return the first present, non-None alias from a request payload."""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def default_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "clock_minute": None,
        "seq": 0,
        "rooms": {},
        "doors": {},
        "links": {},
        "courses": {},
        "reports": {},
        "plans": {},
        "door_events": [],
        "link_changes": [],
        "class_events": [],
        "phase_actuals": {},
        "violation_records": [],
        "idempotency": {},
        "latest_executable_plan_id": None,
        "latest_solve_id": None,
        # Semester fee settlement (see billing.py).
        **{key: {} for key in BILLING_STATE_KEYS if key != "billing_events"},
        "billing_events": [],
        "billing_price_changes": [],
    }


class Service(BillingMixin):
    """All state mutations pass through one re-entrant lock.

    The HTTP layer is threaded; this lock gives the two station confirmations
    a single consistent event/record order.  State is atomically written as
    JSON after every committed mutation.
    """

    def __init__(self, state_path: str | os.PathLike[str] | None = None):
        if state_path is None:
            project_root = Path(__file__).resolve().parents[1]
            state_path = os.environ.get(
                "MUSIC_CENTER_STATE", str(project_root / "data" / "state.json"))
        self.state_path = Path(state_path)
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = __import__("threading").RLock()
        self.state = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.state_path.exists():
            state = default_state()
            self._write_unlocked(state)
            return state
        try:
            with self.state_path.open("r", encoding="utf-8") as handle:
                state = json.load(handle)
        except (json.JSONDecodeError, OSError) as exc:
            raise RuntimeError(f"cannot load state file {self.state_path}: {exc}") from exc
        base = default_state()
        base.update(state)
        for key, value in default_state().items():
            base.setdefault(key, value if not isinstance(value, (dict, list)) else type(value)())
        return base

    def _write_unlocked(self, state: dict[str, Any] | None = None) -> None:
        state = self.state if state is None else state
        tmp = self.state_path.with_name(f".{self.state_path.name}.tmp-{os.getpid()}")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self.state_path)

    def save(self) -> None:
        with self.lock:
            self._write_unlocked()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return copy.deepcopy(self.state)

    def now_minute(self, explicit: Any = None) -> int:
        if explicit is not None and explicit != "":
            return parse_minute(explicit, "minute", minimum=-10**12)
        with self.lock:
            override = self.state.get("clock_minute")
        if override is not None:
            return int(override)
        return int(time.time() // 60)

    def event_minute(self, payload: dict[str, Any], *keys: str) -> int:
        for key in keys:
            value = payload.get(key)
            if value is not None and value != "":
                return self.now_minute(value)
        return self.now_minute()

    def next_seq(self) -> int:
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        return self.state["seq"]

    def new_id(self, prefix: str) -> str:
        return f"{prefix}-{self.next_seq():06d}-{uuid.uuid4().hex[:8]}"

    def idempotent_call(self, key: str | None, payload: Any,
                        operation: Callable[[], Any],
                        status: int = 200) -> tuple[int, dict[str, Any]]:
        with self.lock:
            if key:
                request_hash = hashlib.sha256(
                    json.dumps(payload, ensure_ascii=False, sort_keys=True,
                               default=str).encode("utf-8")).hexdigest()
                stored = self.state["idempotency"].get(key)
                if stored is not None:
                    if stored.get("request_hash") != request_hash:
                        raise Conflict(
                            "IDEMPOTENCY_KEY_REUSED",
                            "Idempotency key was reused with a different request body",
                            {"key": key},
                        )
                    return int(stored.get("status", status)), copy.deepcopy(stored["response"])
                result = operation()
                if isinstance(result, tuple):
                    response_status, response = result
                else:
                    response_status, response = status, result
                self.state["idempotency"][key] = {
                    "request_hash": request_hash,
                    "status": response_status,
                    "response": response,
                }
                self._write_unlocked()
                return response_status, copy.deepcopy(response)
            result = operation()
            if isinstance(result, tuple):
                return result[0], result[1]
            return status, result

    # ------------------------------------------------------------------ clock

    def get_clock(self) -> dict[str, Any]:
        with self.lock:
            return {
                "now_minute": self.now_minute(),
                "clock_minute": self.state.get("clock_minute"),
                "wall_clock_minute": int(time.time() // 60),
                "simulation": self.state.get("clock_minute") is not None,
            }

    def set_clock(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            if payload.get("reset"):
                self.state["clock_minute"] = None
            elif payload.get("advance_minutes") is not None:
                advance = parse_int(payload["advance_minutes"], "advance_minutes", minimum=0)
                current = self.state.get("clock_minute")
                if current is None:
                    current = int(time.time() // 60)
                self.state["clock_minute"] = int(current) + advance
            else:
                value = payload.get("now", payload.get("minute", payload.get("current_minute")))
                if value is None:
                    raise BadRequest("provide now/minute, advance_minutes, or reset=true")
                self.state["clock_minute"] = parse_minute(value, "now", minimum=-10**12)
            self._write_unlocked()
            return self.get_clock()

    # ----------------------------------------------------------------- rooms

    def list_rooms(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(list(self.state["rooms"].values()))

    def get_room(self, room_id: str) -> dict[str, Any]:
        with self.lock:
            room = self.state["rooms"].get(str(room_id))
            if room is None:
                raise NotFound("room", room_id)
            return copy.deepcopy(room)

    def create_room(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            room_id = str(payload.get("id", payload.get("room_id")) or self.new_id("ROOM"))
            if room_id in self.state["rooms"]:
                raise Conflict("ROOM_EXISTS", f"room {room_id} already exists")
            equipment = payload.get("equipment_types", payload.get("equipment",
                                                                  payload.get("equipment_type")))
            if equipment is None:
                equipment = []
            if isinstance(equipment, str):
                equipment = [equipment]
            room = {
                "id": room_id,
                "name": str(payload.get("name") or room_id),
                "equipment_types": [str(x) for x in equipment],
                "capacity": parse_int(payload.get("capacity", 20), "capacity", minimum=1, maximum=1000),
                "status": str(payload.get("status", "active")),
                "note": payload.get("note", ""),
                "created_at_minute": self.now_minute(),
            }
            if room["status"] not in {"active", "maintenance", "closed"}:
                raise BadRequest("room status must be active, maintenance, or closed")
            self.state["rooms"][room_id] = room
            self._write_unlocked()
            return copy.deepcopy(room)

    def update_room(self, room_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            room = self.state["rooms"].get(str(room_id))
            if room is None:
                raise NotFound("room", room_id)
            for field in ("name", "status", "note"):
                if field in payload:
                    room[field] = payload[field]
            if "capacity" in payload:
                room["capacity"] = parse_int(payload["capacity"], "capacity", minimum=1)
            if "equipment_types" in payload or "equipment_type" in payload:
                equipment = payload.get("equipment_types", [payload.get("equipment_type")])
                if isinstance(equipment, str):
                    equipment = [equipment]
                room["equipment_types"] = [str(x) for x in equipment or []]
            if room["status"] not in {"active", "maintenance", "closed"}:
                raise BadRequest("room status must be active, maintenance, or closed")
            self._write_unlocked()
            return copy.deepcopy(room)

    # ----------------------------------------------------------------- doors

    def _ensure_door_locked(self, room_a_id: str, room_b_id: str,
                            payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        for door in self.state["doors"].values():
            pair = {str(door["room_a_id"]), str(door["room_b_id"])}
            if pair == {str(room_a_id), str(room_b_id)}:
                return door
        door_id = str(payload.get("door_id") or payload.get("id") or self.new_id("DOOR"))
        if door_id in self.state["doors"]:
            return self.state["doors"][door_id]
        state_name = str(payload.get("state", payload.get("door_state", "closed")))
        if state_name not in {"open", "closed"}:
            raise BadRequest("door state must be open or closed")
        door = {
            "id": door_id,
            "room_a_id": str(room_a_id),
            "room_b_id": str(room_b_id),
            "state": state_name,
            "version": 1,
            "created_at_minute": self.now_minute(),
        }
        self.state["doors"][door_id] = door
        event = {
            "id": self.new_id("EVT"),
            "seq": self.state["seq"],
            "kind": "door_initial",
            "door_id": door_id,
            "state": state_name,
            "at_minute": self.now_minute(),
            "station_id": str(payload.get("station_id", "model")),
            "operator_id": payload.get("operator_id"),
        }
        self.state["door_events"].append(event)
        door["initial_event_id"] = event["id"]
        return door

    def list_doors(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(list(self.state["doors"].values()))

    def get_door(self, door_id: str) -> dict[str, Any]:
        with self.lock:
            door = self.state["doors"].get(str(door_id))
            if door is None:
                raise NotFound("door", door_id)
            result = copy.deepcopy(door)
            result["events"] = [e for e in self.state["door_events"] if e["door_id"] == door_id]
            return result

    def create_door(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            a = payload.get("room_a_id", payload.get("room_a"))
            b = payload.get("room_b_id", payload.get("room_b"))
            if not a or not b:
                raise BadRequest("room_a_id and room_b_id are required")
            if str(a) not in self.state["rooms"] or str(b) not in self.state["rooms"]:
                raise NotFound("room", f"{a} or {b}")
            if str(a) == str(b):
                raise BadRequest("a door must connect two different rooms")
            door = self._ensure_door_locked(str(a), str(b), payload)
            self._write_unlocked()
            return copy.deepcopy({"door": door, "events": [
                e for e in self.state["door_events"] if e["door_id"] == door["id"]]})

    def confirm_door(self, door_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            door = self.state["doors"].get(str(door_id))
            if door is None:
                raise NotFound("door", door_id)
            state_name = payload.get("state", payload.get("door_state"))
            if state_name is None and "is_open" in payload:
                state_name = "open" if bool(payload["is_open"]) else "closed"
            if state_name not in {"open", "closed"}:
                raise BadRequest("state must be 'open' or 'closed'")
            expected_version = payload.get("expected_version")
            if expected_version is not None and int(expected_version) != int(door.get("version", 1)):
                raise Conflict("DOOR_VERSION_CONFLICT",
                               "door state version changed at another station",
                               {"current_version": door.get("version", 1),
                                "expected_version": int(expected_version),
                                "current_state": door["state"]})
            at = self.event_minute(payload, "at_minute", "confirmed_at", "time",
                                   "minute", "timestamp")
            event = {
                "id": self.new_id("EVT"),
                "seq": self.state["seq"],
                "kind": "door_status_confirmation",
                "door_id": door_id,
                "state": state_name,
                "at_minute": at,
                "wall_time": time.time(),
                "station_id": str(payload.get("station_id", "station-unknown")),
                "operator_id": payload.get("operator_id"),
                "request_id": payload.get("request_id"),
            }
            self.state["door_events"].append(event)
            door["state"] = state_name
            door["version"] = int(door.get("version", 1)) + 1
            door["updated_at_minute"] = at
            door["last_event_id"] = event["id"]

            invalidated = self._revalidate_plans_locked(
                "DOOR_STATE_CONFIRMED", event["id"], effective_at=at)
            violation_record = self._record_violations_locked(
                reason="door_state_confirmation", source_event_id=event["id"], now=at)
            self._write_unlocked()
            return {
                "ok": True,
                "door": copy.deepcopy(door),
                "event": copy.deepcopy(event),
                "invalidated_plans": invalidated,
                "violation_record": copy.deepcopy(violation_record),
                "violations": copy.deepcopy(violation_record["periods"]),
            }

    # ---------------------------------------------------------------- links

    def list_links(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(list(self.state["links"].values()))

    def _ensure_link_locked(self, source_id: str, target_id: str,
                            payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        key = (str(source_id), str(target_id))
        for link in self.state["links"].values():
            if (str(link["source_room_id"]), str(link["target_room_id"])) == key:
                return link
        door_id = payload.get("door_id")
        if not door_id:
            door = self._ensure_door_locked(str(source_id), str(target_id), payload)
            door_id = door["id"]
        else:
            if str(door_id) not in self.state["doors"]:
                raise NotFound("door", str(door_id))
        link_id = str(payload.get("id") or self.new_id("LINK"))
        closed_raw = payload.get(
            "closed_transfer", payload.get(
                "closed", payload.get("closed_coefficient",
                                      payload.get("closed_energy_transfer",
                                                  payload.get("transfer", "0")))))
        open_raw = payload.get(
            "open_transfer", payload.get(
                "open", payload.get("open_coefficient",
                                    payload.get("open_energy_transfer",
                                                payload.get("transfer", "0")))))
        link = {
            "id": link_id,
            "source_room_id": str(source_id),
            "target_room_id": str(target_id),
            "door_id": str(door_id),
            "closed_transfer": canonical_fraction(closed_raw, "closed_transfer"),
            "open_transfer": canonical_fraction(open_raw, "open_transfer"),
            "travel_minutes": parse_int(payload.get("travel_minutes", 0),
                                        "travel_minutes", minimum=0),
            "note": payload.get("note", ""),
        }
        self.state["links"][link_id] = link
        return link

    def create_link(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            source = payload.get("source_room_id", payload.get("from_room_id", payload.get("source")))
            target = payload.get("target_room_id", payload.get("to_room_id", payload.get("target")))
            if not source or not target:
                raise BadRequest("source_room_id and target_room_id are required")
            if str(source) not in self.state["rooms"] or str(target) not in self.state["rooms"]:
                raise NotFound("room", f"{source} or {target}")
            existing = next((l for l in self.state["links"].values()
                             if l["source_room_id"] == str(source)
                             and l["target_room_id"] == str(target)), None)
            if existing is not None:
                raise Conflict("LINK_EXISTS",
                               "a directed acoustic link already exists for this room pair",
                               {"link_id": existing["id"]})
            link = self._ensure_link_locked(str(source), str(target), payload)
            self._write_unlocked()
            return copy.deepcopy(link)

    def create_room_pair(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            a = payload.get("room_a_id", payload.get("room_a", payload.get("a")))
            b = payload.get("room_b_id", payload.get("room_b", payload.get("b")))
            if not a or not b:
                raise BadRequest("room_a_id and room_b_id are required")
            if str(a) not in self.state["rooms"] or str(b) not in self.state["rooms"]:
                raise NotFound("room", f"{a} or {b}")
            door = self._ensure_door_locked(str(a), str(b), payload)
            created_links: list[dict[str, Any]] = []
            directed = payload.get("directed") or payload.get("links") or []
            if not directed:
                directed = [
                    {"source_room_id": a, "target_room_id": b,
                     "closed_transfer": payload.get("closed_transfer_a_to_b",
                                                    payload.get("closed_a_to_b", "0")),
                     "open_transfer": payload.get("open_transfer_a_to_b",
                                                  payload.get("open_a_to_b", "0"))},
                    {"source_room_id": b, "target_room_id": a,
                     "closed_transfer": payload.get("closed_transfer_b_to_a",
                                                    payload.get("closed_b_to_a", "0")),
                     "open_transfer": payload.get("open_transfer_b_to_a",
                                                  payload.get("open_b_to_a", "0"))},
                ]
            for item in directed:
                item = dict(item)
                item.setdefault("door_id", door["id"])
                item.setdefault("travel_minutes", payload.get("travel_minutes", 0))
                source = item.get("source_room_id", item.get("source"))
                target = item.get("target_room_id", item.get("target"))
                existing = next((l for l in self.state["links"].values()
                                 if l["source_room_id"] == str(source)
                                 and l["target_room_id"] == str(target)), None)
                if existing is None:
                    created_links.append(self._ensure_link_locked(str(source), str(target), item))
                else:
                    # Registration of an already-known directed pair is an update.
                    for field, key in (("closed_transfer", "closed_transfer"),
                                       ("open_transfer", "open_transfer")):
                        if key in item:
                            existing[field] = canonical_fraction(item[key], field)
                    if "travel_minutes" in item:
                        existing["travel_minutes"] = parse_int(item["travel_minutes"],
                                                              "travel_minutes", minimum=0)
                    created_links.append(existing)
            self._write_unlocked()
            return {"ok": True, "door": copy.deepcopy(door),
                    "links": copy.deepcopy(created_links)}

    # ------------------------------------------------------------- compliance

    def list_reports(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(list(self.state["reports"].values()))

    def get_report(self, report_id: str) -> dict[str, Any]:
        with self.lock:
            report = self.state["reports"].get(str(report_id))
            if report is None:
                raise NotFound("compliance report", report_id)
            result = copy.deepcopy(report)
            result["violation_records"] = [
                r for r in self.state["violation_records"]
                if r.get("report_id") == report_id]
            result["invalidated_plans"] = [
                {"plan_id": p["id"], "status": p.get("status"),
                 "invalidation": p.get("invalidation")}
                for p in self.state["plans"].values()
                if p.get("invalidated_by_report_id") == report_id
            ]
            return result

    def _normalize_report_entries(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        raw_entries = (payload.get("entries") or payload.get("measurements")
                       or payload.get("readings") or payload.get("items") or [])
        if isinstance(raw_entries, dict):
            raw_entries = [raw_entries]
        normalized: list[dict[str, Any]] = []
        for raw in raw_entries:
            if not isinstance(raw, dict):
                raise BadRequest("report entries must be objects")
            source = raw.get("source_room_id", raw.get("from_room_id", raw.get("source")))
            target = raw.get("target_room_id", raw.get("to_room_id", raw.get("target", raw.get("receiver_room_id"))))
            if not source or not target:
                raise BadRequest("each report entry needs source and target rooms")
            if str(source) not in self.state["rooms"] or str(target) not in self.state["rooms"]:
                raise NotFound("room", f"{source} or {target}")
            state_name = str(raw.get("door_state", raw.get("state", "closed")))
            if state_name not in {"open", "closed"}:
                raise BadRequest("report door_state must be open or closed")
            if "transfer" in raw or "coefficient" in raw or "energy_transfer" in raw:
                transfer = canonical_fraction(
                    raw.get("transfer", raw.get("coefficient", raw.get("energy_transfer"))),
                    "measured transfer")
                normalized.append({
                    "source_room_id": str(source),
                    "target_room_id": str(target),
                    "door_state": state_name,
                    "transfer": transfer,
                    "measured_level": raw.get("measured_level"),
                    "note": raw.get("note", ""),
                })
            else:
                for state_key, field in (("closed", "closed_transfer"), ("open", "open_transfer")):
                    value = raw.get(field, raw.get(f"{state_key}_transfer", raw.get(state_key)))
                    if value is not None:
                        normalized.append({
                            "source_room_id": str(source),
                            "target_room_id": str(target),
                            "door_state": state_key,
                            "transfer": canonical_fraction(value, f"{field}"),
                            "measured_level": raw.get("measured_level"),
                            "note": raw.get("note", ""),
                        })
        if not normalized:
            raise BadRequest("report must contain at least one measured transfer entry")
        return normalized

    def _record_violations_locked(self, *, reason: str, now: int,
                                  report_id: str | None = None,
                                  effective_at: int | None = None,
                                  source_event_id: str | None = None) -> dict[str, Any]:
        model = AcousticModel(self.state)
        audit_time = effective_at if effective_at is not None else now
        fixed = build_fixed_segments(self.state, audit_time)
        periods = evaluate_noise(fixed, model, extra_boundaries=model.timeline_boundaries())
        if effective_at is not None:
            periods = [p for p in periods if int(p["end"]) > int(effective_at)]
        record = {
            "id": self.new_id("VIO"),
            "seq": self.state["seq"],
            "kind": reason,
            "detected_at_minute": now,
            "effective_at_minute": audit_time,
            "report_id": report_id,
            "source_event_id": source_event_id,
            "period_count": len(periods),
            "periods": periods,
        }
        self.state["violation_records"].append(record)
        return record

    def _revalidate_plans_locked(self, reason: str, source_id: str | None = None,
                                 report_id: str | None = None,
                                 effective_at: int | None = None) -> list[dict[str, Any]]:
        model = AcousticModel(self.state)
        now = self.now_minute()
        invalidated: list[dict[str, Any]] = []
        for plan in self.state["plans"].values():
            if plan.get("status") != "executable":
                continue
            segments = []
            for assignment in plan.get("assignments", []):
                segments.append({
                    "segment_id": assignment["assignment_id"],
                    "course_id": assignment["course_id"],
                    "phase_index": assignment["phase_index"],
                    "room_id": assignment["room_id"],
                    "start": assignment["start"],
                    "end": assignment["end"],
                    "duration": assignment.get("phase_duration_minutes",
                                               assignment["end"] - assignment["start"]),
                    "source_level": assignment["source_level"],
                    "max_external_noise": assignment["max_external_noise"],
                    "category": "actual" if assignment.get("state") == "actual" else "planned",
                    "fixed": assignment.get("state") == "actual",
                })
            violations = evaluate_noise(segments, model,
                                        extra_boundaries=model.timeline_boundaries())
            room_conflicts = []
            from .acoustic import find_room_conflicts
            room_conflicts = find_room_conflicts(segments)
            cutoff = effective_at if effective_at is not None else now
            future_violations = [v for v in violations if int(v["end"]) > cutoff]
            affected: set[str] = set()
            for violation in future_violations:
                receiver_assignment = next(
                    (a for a in plan["assignments"]
                     if a["assignment_id"] == violation["receiver_segment_id"]), None)
                if receiver_assignment and receiver_assignment.get("state") != "actual":
                    affected.add(violation["receiver_segment_id"])
                for contribution in violation.get("contributions", []):
                    source_assignment = next(
                        (a for a in plan["assignments"]
                         if a["assignment_id"] == contribution["source_segment_id"]), None)
                    if source_assignment and source_assignment.get("state") != "actual":
                        affected.add(contribution["source_segment_id"])
            planned_conflicts = [
                c for c in room_conflicts
                if any(a["assignment_id"] in {c["left_segment_id"], c["right_segment_id"]}
                       and a.get("state") != "actual" for a in plan["assignments"])
            ]
            if affected or planned_conflicts:
                plan["status"] = "invalidated"
                plan["invalidated_at_minute"] = now
                plan["invalidation_reason"] = reason
                if report_id:
                    plan["invalidated_by_report_id"] = report_id
                if source_id:
                    plan["invalidation_source_id"] = source_id
                plan["invalidation"] = {
                    "reason": reason,
                    "effective_at_minute": cutoff,
                    "affected_assignment_ids": sorted(affected),
                    "violations": future_violations,
                    "room_conflicts": planned_conflicts,
                }
                invalidated.append({
                    "plan_id": plan["id"],
                    "affected_assignment_ids": sorted(affected),
                    "violation_count": len(future_violations),
                    "room_conflict_count": len(planned_conflicts),
                })
                if self.state.get("latest_executable_plan_id") == plan["id"]:
                    self.state["latest_executable_plan_id"] = None
        return invalidated

    def create_compliance_report(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute(payload.get("reported_at", payload.get("received_at")))
            effective_at = parse_minute(
                payload.get("effective_at", payload.get("effective_from", now)),
                "effective_at", minimum=-10**12)
            entries = self._normalize_report_entries(payload)
            report_id = str(payload.get("id") or self.new_id("RPT"))
            if report_id in self.state["reports"]:
                raise Conflict("REPORT_EXISTS", f"report {report_id} already exists")

            change_ids: list[str] = []
            for entry in entries:
                link = self._ensure_link_locked(
                    entry["source_room_id"], entry["target_room_id"],
                    {"door_state": entry["door_state"]})
                change_id = self.new_id("CHG")
                change = {
                    "id": change_id,
                    "seq": self.state["seq"],
                    "link_id": link["id"],
                    "report_id": report_id,
                    "effective_at": effective_at,
                    "door_state": entry["door_state"],
                    "transfer": entry["transfer"],
                    "note": entry.get("note", ""),
                }
                self.state["link_changes"].append(change)
                change_ids.append(change_id)
                entry["link_id"] = link["id"]
                entry["change_id"] = change_id

            report = {
                "id": report_id,
                "kind": "measured_sound_insulation",
                "created_at_minute": now,
                "effective_at_minute": effective_at,
                "station_id": str(payload.get("station_id", "admin")),
                "operator_id": payload.get("operator_id"),
                "note": payload.get("note", ""),
                "entries": entries,
                "change_ids": change_ids,
            }
            self.state["reports"][report_id] = report

            violation_record = self._record_violations_locked(
                reason="compliance_report", now=now, report_id=report_id,
                effective_at=effective_at)
            invalidated = self._revalidate_plans_locked(
                "NEW_MEASURED_INSULATION", report_id=report_id,
                effective_at=effective_at)
            plan_result = self._generate_plan_locked(payload.get("plan_options") or {})
            self._write_unlocked()
            return {
                "ok": True,
                "report": copy.deepcopy(report),
                "violation_record": copy.deepcopy(violation_record),
                "violations": copy.deepcopy(violation_record["periods"]),
                "invalidated_plans": invalidated,
                "plan": copy.deepcopy(plan_result),
            }

    def list_violations(self) -> dict[str, Any]:
        with self.lock:
            now = self.now_minute()
            model = AcousticModel(self.state)
            fixed = build_fixed_segments(self.state, now)
            current = evaluate_noise(fixed, model, extra_boundaries=model.timeline_boundaries())
            return {
                "now_minute": now,
                "current_violations": copy.deepcopy(current),
                "records": copy.deepcopy(list(self.state["violation_records"])),
            }

    # --------------------------------------------------------------- courses

    def list_courses(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(list(self.state["courses"].values()))

    def get_course(self, course_id: str) -> dict[str, Any]:
        with self.lock:
            course = self.state["courses"].get(str(course_id))
            if course is None:
                raise NotFound("course", course_id)
            result = copy.deepcopy(course)
            result["actuals"] = self.state["phase_actuals"].get(str(course_id), {})
            result["events"] = [e for e in self.state["class_events"]
                               if e.get("course_id") == course_id]
            return result

    def _normalize_course(self, payload: dict[str, Any], course_id: str) -> dict[str, Any]:
        window_start = parse_minute(
            first_value(payload, ["window_start", "start_window", "start_time",
                                 "earliest_start", "start"], 0),
            "window_start", minimum=-10**12)
        window_end = parse_minute(
            first_value(payload, ["window_end", "end_window", "end_time",
                                  "latest_end", "end"], 0),
            "window_end", minimum=-10**12)
        if window_end <= window_start:
            raise BadRequest("window_end must be after window_start")
        equipment = first_value(payload, ["equipment_type", "device_type", "equipment"])
        if not equipment:
            raise BadRequest("equipment_type is required")
        reachable = first_value(payload, [
            "reachable_room_ids", "reachable_rooms", "allowed_room_ids",
            "room_ids", "rooms",
        ])
        if isinstance(reachable, str):
            reachable = [reachable]
        if not reachable:
            raise BadRequest("reachable_room_ids is required")
        reachable = [str(x) for x in reachable]
        with self.lock:
            missing = [rid for rid in reachable if rid not in self.state["rooms"]]
        if missing:
            raise NotFound("room", ", ".join(missing))

        raw_phases = payload.get("phases", payload.get("stages"))
        phases: list[dict[str, Any]] = []
        if raw_phases:
            if isinstance(raw_phases, dict):
                raw_phases = [raw_phases]
            for index, raw in enumerate(raw_phases):
                if not isinstance(raw, dict):
                    raise BadRequest(f"phase {index} must be an object")
                duration = parse_int(
                    first_value(raw, ["duration_minutes", "duration", "minutes"], 1),
                    f"phase {index} duration", minimum=1)
                tolerance = parse_int(
                    first_value(raw, [
                        "max_external_noise", "max_outside_noise", "max_noise",
                        "allowed_external_noise", "tolerance", "max_external",
                    ], 0),
                    f"phase {index} max_external_noise", minimum=0)
                transition_allowed = first_value(raw, [
                    "transition_allowed", "can_transition", "allow_room_change",
                    "room_change_allowed", "can_change_room",
                ], None)
                if transition_allowed is None:
                    transition_allowed = first_value(payload, [
                        "transition_allowed", "can_change_rooms", "can_change_room",
                    ], False)
                phases.append({
                    "index": index,
                    "duration_minutes": duration,
                    "max_external_noise": tolerance,
                    "transition_allowed": bool(transition_allowed),
                    "name": raw.get("name", f"阶段 {index + 1}"),
                })
        else:
            duration = parse_int(first_value(payload, ["duration_minutes", "duration"], 1),
                                 "duration_minutes", minimum=1)
            tolerance = parse_int(first_value(payload, [
                "max_external_noise", "max_outside_noise", "max_noise",
                "allowed_external_noise", "tolerance",
            ], 10**9), "max_external_noise", minimum=0)
            single_transition = first_value(payload, [
                "transition_allowed", "can_change_rooms", "can_change_room",
            ], False)
            phases.append({
                "index": 0,
                "duration_minutes": duration,
                "max_external_noise": tolerance,
                "transition_allowed": bool(single_transition),
                "name": payload.get("phase_name", "练习阶段 1"),
            })
        total_duration = sum(p["duration_minutes"] for p in phases)
        if total_duration > window_end - window_start:
            raise BadRequest(
                f"phase durations total {total_duration} minutes exceed window "
                f"{window_end - window_start} minutes")
        transition_minutes = parse_int(first_value(payload, [
            "transition_minutes", "changeover_minutes", "transition_time", "change_minutes",
        ], 5), "transition_minutes", minimum=0, maximum=600)
        max_level = parse_int(first_value(payload, [
            "max_source_level", "source_level", "sound_level",
            "emission_level", "max_volume",
        ], 0), "max_source_level", minimum=0, maximum=10**9)
        status = str(payload.get("status") or (
            "accepted" if payload.get("accepted", True) is not False
            and payload.get("admitted", True) is not False else "draft"))
        if status not in {"accepted", "draft", "canceled"}:
            raise BadRequest("course status must be accepted, draft, or canceled")
        course_name = first_value(payload, ["name", "course_name", "title"], course_id)
        return {
            "id": course_id,
            "name": str(course_name),
            "status": status,
            "window_start": window_start,
            "window_end": window_end,
            "duration_minutes": total_duration,
            "equipment_type": str(equipment),
            "reachable_room_ids": reachable,
            "max_source_level": max_level,
            "transition_minutes": transition_minutes,
            "phases": phases,
            "note": payload.get("note", ""),
            "created_at_minute": self.now_minute(),
            "runtime_state": "not_started",
        }

    def create_course(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            course_id = str(payload.get("id") or self.new_id("COURSE"))
            if course_id in self.state["courses"]:
                raise Conflict("COURSE_EXISTS", f"course {course_id} already exists")
            course = self._normalize_course(payload, course_id)
            self.state["courses"][course_id] = course
            self.state["phase_actuals"].setdefault(course_id, {})
            self._write_unlocked()
            return copy.deepcopy(course)

    def admit_course(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Admit a new determined course and immediately solve all courses."""
        with self.lock:
            course = self.create_course(payload)
            if payload.get("auto_plan", True) is False:
                return {"ok": True, **course, "course": course}
            options = dict(payload.get("plan_options") or {})
            if options.get("now") is None and payload.get("now") is not None:
                options["now"] = payload.get("now")
            plan = self._generate_plan_locked(options)
            self._write_unlocked()
            return {"ok": True, **course, "course": course, "plan": plan}

    def accept_course(self, course_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            course = self.state["courses"].get(str(course_id))
            if course is None:
                raise NotFound("course", course_id)
            course["status"] = "accepted"
            if payload and payload.get("note"):
                course["note"] = payload["note"]
            self._write_unlocked()
            return copy.deepcopy(course)

    def cancel_course(self, course_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            course = self.state["courses"].get(str(course_id))
            if course is None:
                raise NotFound("course", course_id)
            if course.get("runtime_state") == "active":
                raise Conflict("COURSE_ACTIVE",
                               "active course must be ended with confirm-end before cancellation")
            course["status"] = "canceled"
            self._write_unlocked()
            return copy.deepcopy(course)

    # ------------------------------------------------------------ plan solve

    def _model_signature_locked(self) -> dict[str, Any]:
        return {
            "link_count": len(self.state["links"]),
            "change_count": len(self.state["link_changes"]),
            "door_event_count": len(self.state["door_events"]),
            "latest_report_id": next(iter(self.state["reports"]), None)
            if False else sorted(self.state["reports"].values(),
                                 key=lambda r: int(r.get("created_at_minute", 0)))[-1]["id"]
            if self.state["reports"] else None,
        }

    def _generate_plan_locked(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = options or {}
        now = self.now_minute(options.get("now"))
        result = solve_schedule(self.state, now)
        plan_id = self.new_id("PLAN")
        plan: dict[str, Any] = {
            "id": plan_id,
            "seq": self.state["seq"],
            "created_at_minute": now,
            "created_wall_time": time.time(),
            "options": options,
            "model_signature": self._model_signature_locked(),
        }
        plan.update(result)
        self.state["plans"][plan_id] = plan
        self.state["latest_solve_id"] = plan_id
        if result["status"] == "executable":
            self.state["latest_executable_plan_id"] = plan_id
            for other in self.state["plans"].values():
                if other["id"] != plan_id and other.get("status") == "executable":
                    other["status"] = "superseded"
                    other["superseded_by"] = plan_id
        result["plan_id"] = plan_id
        return result

    def generate_plan(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            result = self._generate_plan_locked(payload or {})
            self._write_unlocked()
            return copy.deepcopy(result)

    def list_plans(self) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy([
                {"id": p["id"], "status": p.get("status"),
                 "created_at_minute": p.get("created_at_minute"),
                 "now": p.get("now"), "plan_id": p["id"],
                 "course_count": len({a["course_id"] for a in p.get("assignments", [])}),
                 "assignment_count": len(p.get("assignments", [])),
                 "required_relocations": len(p.get("required_relocations", [])),
                 "reasons": p.get("reasons", []),
                 "invalidated_by_report_id": p.get("invalidated_by_report_id")}
                for p in sorted(self.state["plans"].values(),
                                key=lambda x: int(x.get("seq", x.get("created_at_minute", 0))))
            ])

    def get_plan(self, plan_id: str) -> dict[str, Any]:
        with self.lock:
            plan = self.state["plans"].get(str(plan_id))
            if plan is None:
                raise NotFound("plan", plan_id)
            return copy.deepcopy(plan)

    def latest_plan(self, status: str | None = None) -> dict[str, Any]:
        with self.lock:
            if status == "infeasible":
                plan_id = self.state.get("latest_solve_id")
            else:
                plan_id = self.state.get("latest_executable_plan_id")
                if status == "latest":
                    plan_id = self.state.get("latest_solve_id")
            if not plan_id or plan_id not in self.state["plans"]:
                raise NotFound("plan", "latest")
            return copy.deepcopy(self.state["plans"][plan_id])

    def validate_plan(self, plan_id: str) -> dict[str, Any]:
        with self.lock:
            plan = self.state["plans"].get(str(plan_id))
            if plan is None:
                raise NotFound("plan", plan_id)
            model = AcousticModel(self.state)
            invalidated = self._revalidate_plans_locked("MANUAL_VALIDATION", source_id=plan_id)
            self._write_unlocked()
            return {"ok": True, "plan_id": plan_id,
                    "plan_status": self.state["plans"][plan_id].get("status"),
                    "invalidated": invalidated}

    # ------------------------------------------------------- actual confirm

    def _append_class_event_locked(self, event: dict[str, Any]) -> dict[str, Any]:
        event["id"] = self.new_id("EVT")
        event["seq"] = self.state["seq"]
        self.state["class_events"].append(event)
        return event

    def _check_actual_room_occupancy_locked(self, room_id: str, start: int, end: int,
                                            exclude_segment_id: str | None = None) -> None:
        from .acoustic import find_room_conflicts
        existing = build_fixed_segments(self.state, -10**12)
        candidate = [{
            "segment_id": "actual-candidate", "course_id": "__candidate__",
            "phase_index": 0, "room_id": room_id, "start": start, "end": end,
            "duration": end - start, "source_level": 0, "max_external_noise": 0,
        }]
        conflicts = find_room_conflicts(existing + candidate)
        conflicts = [c for c in conflicts
                     if c["left_segment_id"] == "actual-candidate"
                     or c["right_segment_id"] == "actual-candidate"]
        if conflicts:
            raise Conflict("ROOM_ACTUAL_OCCUPIED",
                          f"room {room_id} already has a confirmed practice in this interval",
                          {"conflicts": conflicts})

    def confirm_start(self, course_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            course = self.state["courses"].get(str(course_id))
            if course is None:
                raise NotFound("course", course_id)
            if course.get("status") != "accepted":
                raise Conflict("COURSE_NOT_ACCEPTED",
                               f"course {course_id} is {course.get('status')}")
            if course.get("runtime_state") == "ended":
                raise Conflict("COURSE_ENDED", f"course {course_id} has already ended")
            at = self.event_minute(payload, "at_minute", "confirmed_at", "time",
                                   "minute", "timestamp")
            room_id = payload.get("room_id", payload.get("arrived_room_id",
                                                        payload.get("actual_room_id",
                                                                    payload.get("room"))))
            if not room_id:
                raise BadRequest("room_id is required to confirm actual arrival")
            room_id = str(room_id)
            if room_id not in self.state["rooms"]:
                raise NotFound("room", room_id)
            phase_index = parse_int(payload.get("phase_index", 0), "phase_index", minimum=0)
            phases = course.get("phases") or []
            if phase_index >= len(phases):
                raise BadRequest("phase_index is outside the course phases")
            actuals = self.state["phase_actuals"].setdefault(course_id, {})
            if str(phase_index) in actuals:
                raise Conflict("START_ALREADY_CONFIRMED",
                               f"phase {phase_index} of course {course_id} already started",
                               {"actual": copy.deepcopy(actuals[str(phase_index)])})
            phase = phases[phase_index]
            duration = int(phase["duration_minutes"])
            end = at + duration
            self._check_actual_room_occupancy_locked(room_id, at, end)

            allowed = room_id in course.get("reachable_room_ids", [])
            room_equipment = list(self.state["rooms"][room_id].get("equipment_types") or [])
            equipment_ok = (not course.get("equipment_type")
                            or course["equipment_type"] in room_equipment)
            warnings: list[str] = []
            if not allowed:
                warnings.append("CONFIRMED_ROOM_NOT_IN_REACHABLE_LIST")
            if not equipment_ok:
                warnings.append("CONFIRMED_ROOM_EQUIPMENT_MISMATCH")
            if at < int(course["window_start"]) or end > int(course["window_end"]):
                warnings.append("ACTUAL_INTERVAL_OUTSIDE_DECLARED_WINDOW")

            event = self._append_class_event_locked({
                "kind": "class_start_confirmation",
                "course_id": course_id,
                "phase_index": phase_index,
                "room_id": room_id,
                "at_minute": at,
                "wall_time": time.time(),
                "station_id": str(payload.get("station_id", "station-unknown")),
                "operator_id": payload.get("operator_id"),
                "request_id": payload.get("request_id"),
                "arrived": True,
            })
            actual_id = self.new_id("ACT")
            actual = {
                "id": actual_id,
                "course_id": course_id,
                "phase_index": phase_index,
                "room_id": room_id,
                "started_at": at,
                "expected_end": end,
                "ended_at": None,
                "status": "active",
                "station_id": payload.get("station_id", "station-unknown"),
                "operator_id": payload.get("operator_id"),
                "start_event_id": event["id"],
                "room_allowed": allowed and equipment_ok,
                "warnings": warnings,
            }
            actuals[str(phase_index)] = actual
            course["runtime_state"] = "active"
            course["current_phase_index"] = phase_index
            violation_record = self._record_violations_locked(
                reason="class_start", source_event_id=event["id"], now=at)
            self._write_unlocked()
            return {
                "ok": True,
                "event": copy.deepcopy(event),
                "actual": copy.deepcopy(actual),
                "course": copy.deepcopy(course),
                "violation_record": copy.deepcopy(violation_record),
                "violations": copy.deepcopy(violation_record["periods"]),
            }

    def _active_actual_locked(self, course_id: str,
                              phase_index: Any = None) -> tuple[int, dict[str, Any]]:
        actuals = self.state["phase_actuals"].get(course_id, {})
        if phase_index is not None:
            idx = int(phase_index)
            actual = actuals.get(str(idx))
            if actual is None:
                raise NotFound("phase actual", f"{course_id}:{idx}")
            return idx, actual
        candidates = [(int(i), a) for i, a in actuals.items() if a.get("ended_at") is None]
        if not candidates:
            raise Conflict("NO_ACTIVE_PHASE", f"course {course_id} has no active practice phase")
        return sorted(candidates, key=lambda x: x[0])[-1]

    def confirm_transition(self, course_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            course = self.state["courses"].get(str(course_id))
            if course is None:
                raise NotFound("course", course_id)
            if course.get("runtime_state") != "active":
                raise Conflict("COURSE_NOT_ACTIVE",
                               f"course {course_id} runtime state is {course.get('runtime_state')}")
            from_index, previous = self._active_actual_locked(
                course_id, payload.get("from_phase_index"))
            phases = course.get("phases") or []
            to_index = parse_int(payload.get("to_phase_index", from_index + 1),
                                 "to_phase_index", minimum=0)
            if to_index != from_index + 1:
                raise BadRequest("transition must go to the immediately following phase")
            if to_index >= len(phases):
                raise BadRequest("there is no following practice phase")
            destination = str(first_value(payload, [
                "to_room_id", "destination_room_id", "arrived_room_id",
                "room_id", "room",
            ], "") or "")
            if not destination:
                raise BadRequest("to_room_id is required for transition confirmation")
            if destination not in self.state["rooms"]:
                raise NotFound("room", destination)
            arrived_at = self.event_minute(payload, "arrived_at", "arrival_at",
                                           "arrived_minute", "arrival_minute",
                                           "at_minute", "confirmed_at", "time")
            phase_end = int(previous.get("ended_at") or previous["expected_end"])
            source_room = str(previous["room_id"])
            required_gap = None
            if destination != source_room:
                required_gap = self._transition_gap_locked(course, from_index,
                                                           source_room, destination)
                if required_gap is None:
                    raise Conflict(
                        "TRANSITION_BOUNDARY_NOT_ALLOWED",
                        f"course {course_id} may not change room after phase {from_index}",
                        {"course_id": course_id, "phase_index": from_index,
                         "from_room_id": source_room, "to_room_id": destination})
                available_gap = arrived_at - phase_end
                if available_gap < required_gap:
                    raise Conflict(
                        "TRANSITION_TOO_SHORT",
                        f"transition requires {required_gap} minutes; "
                        f"only {available_gap} minutes are recorded",
                        {"required_gap_minutes": required_gap,
                         "available_gap_minutes": available_gap,
                         "phase_end": phase_end, "arrived_at": arrived_at})
            elif arrived_at < phase_end:
                raise Conflict("PHASE_BOUNDARY_NOT_REACHED",
                               f"next phase cannot start before boundary minute {phase_end}")

            next_duration = int(phases[to_index]["duration_minutes"])
            self._check_actual_room_occupancy_locked(destination, arrived_at,
                                                      arrived_at + next_duration)

            event = self._append_class_event_locked({
                "kind": "transition_confirmation",
                "course_id": course_id,
                "from_phase_index": from_index,
                "to_phase_index": to_index,
                "from_room_id": source_room,
                "to_room_id": destination,
                "departed_at_minute": payload.get("departed_at"),
                "arrived_at_minute": arrived_at,
                "at_minute": arrived_at,
                "wall_time": time.time(),
                "station_id": str(payload.get("station_id", "station-unknown")),
                "operator_id": payload.get("operator_id"),
                "request_id": payload.get("request_id"),
            })
            previous["ended_at"] = phase_end
            previous["status"] = "completed"
            previous["transition_event_id"] = event["id"]

            room_equipment = list(self.state["rooms"][destination].get("equipment_types") or [])
            allowed = destination in course.get("reachable_room_ids", [])
            equipment_ok = (not course.get("equipment_type")
                            or course["equipment_type"] in room_equipment)
            next_actual = {
                "id": self.new_id("ACT"),
                "course_id": course_id,
                "phase_index": to_index,
                "room_id": destination,
                "started_at": arrived_at,
                "expected_end": arrived_at + next_duration,
                "ended_at": None,
                "status": "active",
                "station_id": payload.get("station_id", "station-unknown"),
                "operator_id": payload.get("operator_id"),
                "transition_event_id": event["id"],
                "start_event_id": event["id"],
                "room_allowed": allowed and equipment_ok,
                "warnings": [] if allowed and equipment_ok else [
                    "CONFIRMED_ROOM_OUTSIDE_DECLARED_CONSTRAINTS"],
            }
            self.state["phase_actuals"][course_id][str(to_index)] = next_actual
            course["current_phase_index"] = to_index
            violation_record = self._record_violations_locked(
                reason="transition_confirmation", source_event_id=event["id"], now=arrived_at)
            self._write_unlocked()
            return {
                "ok": True,
                "event": copy.deepcopy(event),
                "previous_actual": copy.deepcopy(previous),
                "actual": copy.deepcopy(next_actual),
                "course": copy.deepcopy(course),
                "violation_record": copy.deepcopy(violation_record),
                "violations": copy.deepcopy(violation_record["periods"]),
            }

    def _transition_gap_locked(self, course: dict[str, Any], earlier_index: int,
                                earlier_room: str, later_room: str) -> int | None:
        from .scheduler import transition_minutes_between
        return transition_minutes_between(self.state, course, earlier_index,
                                         earlier_room, later_room)

    def confirm_end(self, course_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            course = self.state["courses"].get(str(course_id))
            if course is None:
                raise NotFound("course", course_id)
            if course.get("runtime_state") != "active":
                raise Conflict("COURSE_NOT_ACTIVE",
                               f"course {course_id} runtime state is {course.get('runtime_state')}")
            phase_index, active = self._active_actual_locked(course_id,
                                                            payload.get("phase_index"))
            at = self.event_minute(payload, "ended_at", "ended_minute", "finished_at",
                                   "at_minute", "confirmed_at", "time")
            expected_end = int(active["expected_end"])
            event = self._append_class_event_locked({
                "kind": "class_end_confirmation",
                "course_id": course_id,
                "phase_index": phase_index,
                "room_id": active["room_id"],
                "at_minute": at,
                "wall_time": time.time(),
                "station_id": str(payload.get("station_id", "station-unknown")),
                "operator_id": payload.get("operator_id"),
                "request_id": payload.get("request_id"),
                "early": at < expected_end,
                "late": at > expected_end,
            })
            active["ended_at"] = at
            active["status"] = "ended" if at >= expected_end else "ended_early"
            active["end_event_id"] = event["id"]
            course["runtime_state"] = "ended"
            course["ended_at_minute"] = at
            violation_record = self._record_violations_locked(
                reason="class_end", source_event_id=event["id"], now=at)
            self._write_unlocked()
            return {
                "ok": True,
                "event": copy.deepcopy(event),
                "actual": copy.deepcopy(active),
                "course": copy.deepcopy(course),
                "violation_record": copy.deepcopy(violation_record),
                "violations": copy.deepcopy(violation_record["periods"]),
            }

    # ------------------------------------------------------------------ demo

    def seed_demo(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        with self.lock:
            if payload.get("reset"):
                self.state = default_state()
                self._write_unlocked()
            base = self.now_minute(payload.get("base_minute"))
            # The built-in scenario is a deterministic local simulation anchored
            # at the requested (or current) minute.
            self.state["clock_minute"] = base
            rooms = [
                {"id": "R-A", "name": "A 琴房（钢琴/小提琴）", "equipment_types": ["piano", "violin"], "capacity": 8},
                {"id": "R-B", "name": "B 琴房（小提琴）", "equipment_types": ["violin"], "capacity": 6},
                {"id": "R-C", "name": "C 打击乐房", "equipment_types": ["percussion"], "capacity": 12},
            ]
            for room in rooms:
                self.state["rooms"].setdefault(room["id"], {
                    **room, "status": "active", "note": "local demo model",
                    "created_at_minute": base})
            door_ab = self._ensure_door_locked("R-A", "R-B", {"id": "D-AB", "state": "closed"})
            door_bc = self._ensure_door_locked("R-B", "R-C", {"id": "D-BC", "state": "closed"})
            pairs = [
                ("L-AB", "R-A", "R-B", "D-AB", "1/100", "1/10", 2),
                ("L-BA", "R-B", "R-A", "D-AB", "1/200", "1/20", 2),
                ("L-BC", "R-B", "R-C", "D-BC", "1/100", "1/8", 2),
                ("L-CB", "R-C", "R-B", "D-BC", "1/50", "1/4", 2),
            ]
            for lid, s, t, did, closed, open_, travel in pairs:
                if lid not in self.state["links"]:
                    self.state["links"][lid] = {
                        "id": lid, "source_room_id": s, "target_room_id": t,
                        "door_id": did, "closed_transfer": closed,
                        "open_transfer": open_, "travel_minutes": travel, "note": "demo"}
            courses = [
                {
                    "id": "C-PIANO", "name": "钢琴启蒙", "status": "accepted",
                    "window_start": base, "window_end": base + 180,
                    "duration_minutes": 60, "equipment_type": "piano",
                    "reachable_room_ids": ["R-A"], "max_source_level": 80,
                    "transition_minutes": 5,
                    "phases": [{"index": 0, "name": "基础练习", "duration_minutes": 60,
                                "max_external_noise": 30, "transition_allowed": False}],
                    "runtime_state": "not_started", "note": "demo",
                },
                {
                    "id": "C-VIOLIN", "name": "小提琴重奏", "status": "accepted",
                    "window_start": base, "window_end": base + 180,
                    "duration_minutes": 65, "equipment_type": "violin",
                    "reachable_room_ids": ["R-B", "R-A"], "max_source_level": 70,
                    "transition_minutes": 5,
                    "phases": [
                        {"index": 0, "name": "音阶", "duration_minutes": 30,
                         "max_external_noise": 5, "transition_allowed": True},
                        {"index": 1, "name": "合奏", "duration_minutes": 35,
                         "max_external_noise": 10, "transition_allowed": False},
                    ],
                    "runtime_state": "not_started", "note": "demo",
                },
                {
                    "id": "C-PERC", "name": "打击乐小组", "status": "accepted",
                    "window_start": base, "window_end": base + 180,
                    "duration_minutes": 45, "equipment_type": "percussion",
                    "reachable_room_ids": ["R-C"], "max_source_level": 120,
                    "transition_minutes": 5,
                    "phases": [{"index": 0, "name": "节奏练习", "duration_minutes": 45,
                                "max_external_noise": 20, "transition_allowed": False}],
                    "runtime_state": "not_started", "note": "demo",
                },
            ]
            for course in courses:
                self.state["courses"].setdefault(course["id"], course)
                self.state["phase_actuals"].setdefault(course["id"], {})
            self._write_unlocked()
            plan = self._generate_plan_locked({})
            self._write_unlocked()
            return {"ok": True, "base_minute": base,
                    "rooms": self.list_rooms(), "doors": self.list_doors(),
                    "courses": self.list_courses(), "initial_plan": plan}
