"""Acoustic model and exact integer-rational noise checking.

Energy units are integer linear units.  A source emits an integer level and a
directed room pair contributes ``source_level * rational_transfer``.  All sums
use :class:`fractions.Fraction`, so adding rational coefficients is exact.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Iterable

from .rational_utils import fraction_json, parse_fraction


def frac_data(value: Fraction) -> dict[str, int | str | float]:
    return fraction_json(value)


def segment_dict(segment: dict[str, Any]) -> dict[str, Any]:
    """Normalize the small segment shape used by scheduler and records."""
    return {
        "segment_id": str(segment["segment_id"]),
        "course_id": str(segment["course_id"]),
        "phase_index": int(segment["phase_index"]),
        "room_id": str(segment["room_id"]),
        "start": int(segment["start"]),
        "end": int(segment["end"]),
        "duration": int(segment.get("duration", segment["end"] - segment["start"])),
        "source_level": int(segment["source_level"]),
        "max_external_noise": int(segment["max_external_noise"]),
        "category": segment.get("category", "planned"),
        "fixed": bool(segment.get("fixed", segment.get("category") == "actual")),
    }


class AcousticModel:
    """Coefficient and door-state timeline built from persisted state."""

    def __init__(self, state: dict[str, Any]):
        self.state = state
        self.links: dict[tuple[str, str], dict[str, Any]] = {
            (str(link["source_room_id"]), str(link["target_room_id"])): link
            for link in state.get("links", {}).values()
        }
        self.changes = list(state.get("link_changes", []))
        self.door_events: dict[str, list[dict[str, Any]]] = {}
        for event in state.get("door_events", []):
            self.door_events.setdefault(str(event["door_id"]), []).append(event)
        for events in self.door_events.values():
            events.sort(key=lambda e: (int(e.get("at_minute", 0)), int(e.get("seq", 0))))
        self.doors = state.get("doors", {})

    def timeline_boundaries(self) -> set[int]:
        boundaries: set[int] = set()
        for change in self.changes:
            boundaries.add(int(change["effective_at"]))
        for events in self.door_events.values():
            for event in events:
                boundaries.add(int(event["at_minute"]))
        return boundaries

    def door_state(self, door_id: str | None, at_minute: int) -> str:
        if not door_id:
            return "closed"
        events = self.door_events.get(str(door_id), [])
        chosen: dict[str, Any] | None = None
        for event in events:
            if int(event["at_minute"]) <= at_minute:
                chosen = event
            else:
                break
        if chosen is not None:
            return str(chosen.get("state", "closed"))
        door = self.doors.get(str(door_id))
        return str((door or {}).get("state", "closed"))

    def transfer(self, source_room_id: str, target_room_id: str,
                 at_minute: int) -> Fraction:
        link = self.links.get((str(source_room_id), str(target_room_id)))
        if link is None:
            # Same-room direct energy is not an adjacent-room transfer.  Room
            # occupancy constraints prevent two practice segments in one room.
            if source_room_id == target_room_id:
                return Fraction(1, 1)
            return Fraction(0, 1)

        door_id = link.get("door_id")
        state_name = self.door_state(door_id, at_minute)
        field = "open_transfer" if state_name == "open" else "closed_transfer"
        raw = link.get(field)
        if raw is None:
            raw = link.get("transfer", "0")
        coefficient = parse_fraction(raw, f"link {source_room_id}->{target_room_id} {state_name}")

        applicable: list[dict[str, Any]] = []
        for change in self.changes:
            if str(change.get("link_id")) != str(link.get("id")):
                continue
            if str(change.get("door_state", "closed")) != state_name:
                continue
            if int(change["effective_at"]) <= at_minute:
                applicable.append(change)
        if applicable:
            latest = max(applicable, key=lambda c: (int(c["effective_at"]), int(c.get("seq", 0))))
            coefficient = parse_fraction(latest["transfer"], "reported transfer")
        return coefficient

    def link_for(self, source_room_id: str, target_room_id: str) -> dict[str, Any] | None:
        return self.links.get((str(source_room_id), str(target_room_id)))


def _boundaries(segments: Iterable[dict[str, Any]],
                extra: Iterable[int] | None = None) -> list[int]:
    values: set[int] = set()
    for segment in segments:
        values.add(int(segment["start"]))
        values.add(int(segment["end"]))
    for value in extra or []:
        values.add(int(value))
    return sorted(value for value in values if value is not None)


def _contributions(source: dict[str, Any], receiver: dict[str, Any],
                   model: AcousticModel, at_minute: int) -> dict[str, Any] | None:
    if source["segment_id"] == receiver["segment_id"]:
        return None
    coefficient = model.transfer(source["room_id"], receiver["room_id"], at_minute)
    if coefficient == 0:
        return None
    weighted = Fraction(int(source["source_level"])) * coefficient
    if weighted == 0:
        return None
    return {
        "source_segment_id": source["segment_id"],
        "course_id": source["course_id"],
        "phase_index": source["phase_index"],
        "source_room_id": source["room_id"],
        "receiver_room_id": receiver["room_id"],
        "door_state": model.door_state(
            model.link_for(source["room_id"], receiver["room_id"]).get("door_id")
            if model.link_for(source["room_id"], receiver["room_id"]) else None,
            at_minute,
        ),
        "coefficient": str(coefficient),
        "coefficient_value": frac_data(coefficient),
        "source_level": int(source["source_level"]),
        "weighted_energy": str(weighted),
        "weighted_energy_value": frac_data(weighted),
    }


def _merge_periods(raw: list[dict[str, Any]], key_fields: tuple[str, ...]) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    for item in raw:
        key = tuple(item.get(field) for field in key_fields)
        signature = repr(item.get("contributions"))
        if (merged and tuple(merged[-1].get(field) for field in key_fields) == key
                and int(merged[-1]["end"]) == int(item["start"])
                and repr(merged[-1].get("contributions")) == signature
                and str(merged[-1].get("load")) == str(item.get("load"))):
            merged[-1]["end"] = item["end"]
            merged[-1]["minute_count"] = int(merged[-1]["end"]) - int(merged[-1]["start"])
            continue
        copy = dict(item)
        copy["minute_count"] = int(copy["end"]) - int(copy["start"])
        merged.append(copy)
    return merged


def evaluate_noise(segments: list[dict[str, Any]], model: AcousticModel,
                   extra_boundaries: Iterable[int] | None = None) -> list[dict[str, Any]]:
    """Return merged violating time periods for one complete segment set."""
    normalized = [segment_dict(s) for s in segments]
    boundaries = _boundaries(normalized, extra_boundaries)
    raw_violations: list[dict[str, Any]] = []

    for start, end in zip(boundaries, boundaries[1:]):
        if end <= start:
            continue
        active = [s for s in normalized if s["start"] < end and s["end"] > start]
        for receiver in active:
            contributions: list[dict[str, Any]] = []
            load = Fraction(0)
            for source in active:
                contribution = _contributions(source, receiver, model, start)
                if contribution:
                    contributions.append(contribution)
                    load += parse_fraction(contribution["weighted_energy"])
            tolerance = int(receiver["max_external_noise"])
            if load > tolerance:
                excess = load - tolerance
                raw_violations.append({
                    "start": start,
                    "end": end,
                    "receiver_segment_id": receiver["segment_id"],
                    "course_id": receiver["course_id"],
                    "phase_index": receiver["phase_index"],
                    "receiver_room_id": receiver["room_id"],
                    "tolerance": tolerance,
                    "load": str(load),
                    "load_value": frac_data(load),
                    "excess": str(excess),
                    "excess_value": frac_data(excess),
                    "contributions": contributions,
                })
    return _merge_periods(raw_violations, (
        "receiver_segment_id", "course_id", "phase_index", "receiver_room_id",
        "tolerance", "load",
    ))


def find_room_conflicts(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized = [segment_dict(s) for s in segments]
    conflicts: list[dict[str, Any]] = []
    for i, left in enumerate(normalized):
        for right in normalized[i + 1:]:
            if left["room_id"] != right["room_id"]:
                continue
            if left["start"] < right["end"] and right["start"] < left["end"]:
                conflicts.append({
                    "room_id": left["room_id"],
                    "start": max(left["start"], right["start"]),
                    "end": min(left["end"], right["end"]),
                    "left_segment_id": left["segment_id"],
                    "right_segment_id": right["segment_id"],
                    "left_course_id": left["course_id"],
                    "right_course_id": right["course_id"],
                    "left_phase_index": left["phase_index"],
                    "right_phase_index": right["phase_index"],
                })
    return conflicts


def analyze_schedule(fixed_segments: list[dict[str, Any]],
                     planned_segments: list[dict[str, Any]],
                     model: AcousticModel,
                     extra_boundaries: Iterable[int] | None = None) -> dict[str, Any]:
    """Check a continuation without letting unavoidable fixed-fixed violations
    become new plan violations.

    A planned receiver must satisfy its tolerance with fixed plus planned
    energy.  A fixed receiver already violating from fixed practice must not
    receive any additional planned contribution.  A fixed receiver within
    tolerance must remain within tolerance after planned sources.
    """
    fixed = [segment_dict(s) for s in fixed_segments]
    planned = [segment_dict(s) for s in planned_segments]
    all_segments = fixed + planned
    extras = list(extra_boundaries or []) + list(model.timeline_boundaries())
    boundaries = _boundaries(all_segments, extras)

    existing_raw: list[dict[str, Any]] = []
    new_raw: list[dict[str, Any]] = []

    for start, end in zip(boundaries, boundaries[1:]):
        if end <= start:
            continue
        active_fixed = [s for s in fixed if s["start"] < end and s["end"] > start]
        active_planned = [s for s in planned if s["start"] < end and s["end"] > start]
        receivers = active_fixed + active_planned
        seen_receivers: set[str] = set()
        for receiver in receivers:
            if receiver["segment_id"] in seen_receivers:
                continue
            seen_receivers.add(receiver["segment_id"])

            fixed_contribs: list[dict[str, Any]] = []
            fixed_load = Fraction(0)
            for source in active_fixed:
                contribution = _contributions(source, receiver, model, start)
                if contribution:
                    fixed_contribs.append(contribution)
                    fixed_load += parse_fraction(contribution["weighted_energy"])

            planned_contribs: list[dict[str, Any]] = []
            planned_load = Fraction(0)
            for source in active_planned:
                contribution = _contributions(source, receiver, model, start)
                if contribution:
                    planned_contribs.append(contribution)
                    planned_load += parse_fraction(contribution["weighted_energy"])

            tolerance = int(receiver["max_external_noise"])
            is_planned_receiver = receiver.get("category") == "planned" or not receiver.get("fixed")

            if is_planned_receiver:
                total = fixed_load + planned_load
                if total > tolerance:
                    excess = total - tolerance
                    new_raw.append({
                        "kind": "NOISE_LIMIT_EXCEEDED",
                        "start": start,
                        "end": end,
                        "receiver_segment_id": receiver["segment_id"],
                        "course_id": receiver["course_id"],
                        "phase_index": receiver["phase_index"],
                        "receiver_room_id": receiver["room_id"],
                        "tolerance": tolerance,
                        "fixed_load": str(fixed_load),
                        "planned_load": str(planned_load),
                        "load": str(total),
                        "load_value": frac_data(total),
                        "excess": str(excess),
                        "excess_value": frac_data(excess),
                        "contributions": fixed_contribs + planned_contribs,
                    })
                continue

            if fixed_load > tolerance:
                excess = fixed_load - tolerance
                existing_raw.append({
                    "kind": "EXISTING_ACTUAL_VIOLATION",
                    "start": start,
                    "end": end,
                    "receiver_segment_id": receiver["segment_id"],
                    "course_id": receiver["course_id"],
                    "phase_index": receiver["phase_index"],
                    "receiver_room_id": receiver["room_id"],
                    "tolerance": tolerance,
                    "load": str(fixed_load),
                    "load_value": frac_data(fixed_load),
                    "excess": str(excess),
                    "excess_value": frac_data(excess),
                    "contributions": fixed_contribs,
                })
                if planned_load > 0:
                    increased = fixed_load + planned_load - tolerance
                    new_raw.append({
                        "kind": "INCREASED_EXISTING_VIOLATION",
                        "start": start,
                        "end": end,
                        "receiver_segment_id": receiver["segment_id"],
                        "course_id": receiver["course_id"],
                        "phase_index": receiver["phase_index"],
                        "receiver_room_id": receiver["room_id"],
                        "tolerance": tolerance,
                        "fixed_load": str(fixed_load),
                        "planned_load": str(planned_load),
                        "load": str(fixed_load + planned_load),
                        "load_value": frac_data(fixed_load + planned_load),
                        "excess": str(increased),
                        "excess_value": frac_data(increased),
                        "contributions": fixed_contribs + planned_contribs,
                    })
            elif fixed_load + planned_load > tolerance:
                total = fixed_load + planned_load
                excess = total - tolerance
                new_raw.append({
                    "kind": "NOISE_LIMIT_EXCEEDED",
                    "start": start,
                    "end": end,
                    "receiver_segment_id": receiver["segment_id"],
                    "course_id": receiver["course_id"],
                    "phase_index": receiver["phase_index"],
                    "receiver_room_id": receiver["room_id"],
                    "tolerance": tolerance,
                    "fixed_load": str(fixed_load),
                    "planned_load": str(planned_load),
                    "load": str(total),
                    "load_value": frac_data(total),
                    "excess": str(excess),
                    "excess_value": frac_data(excess),
                    "contributions": fixed_contribs + planned_contribs,
                })

    existing_violations = _merge_periods(existing_raw, (
        "receiver_segment_id", "course_id", "phase_index", "receiver_room_id",
        "tolerance", "load", "kind",
    ))
    new_violations = _merge_periods(new_raw, (
        "kind", "receiver_segment_id", "course_id", "phase_index",
        "receiver_room_id", "tolerance", "load",
    ))
    all_conflicts = find_room_conflicts(all_segments)
    planned_ids = {s["segment_id"] for s in planned}
    room_conflicts = [
        conflict for conflict in all_conflicts
        if conflict["left_segment_id"] in planned_ids or conflict["right_segment_id"] in planned_ids
    ]
    return {
        "ok": not new_violations and not room_conflicts,
        "existing_violations": existing_violations,
        "new_violations": new_violations,
        "room_conflicts": room_conflicts,
        "all_room_conflicts": all_conflicts,
    }
