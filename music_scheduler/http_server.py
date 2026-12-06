"""Stdlib ThreadingHTTPServer adapter for the music-room scheduling service."""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .errors import ApiError
from .service import Service

API_CATALOG = {
    "service": "district-youth-center-instrument-room-scheduler",
    "description": "Local integer-rational acoustic room scheduling simulation",
    "endpoints": [
        "GET  /health",
        "GET  /api/state",
        "GET/POST /api/clock",
        "POST /api/demo/seed",
        "GET/POST /api/rooms",
        "PATCH/GET /api/rooms/{room_id}",
        "GET/POST /api/doors",
        "GET /api/doors/{door_id}",
        "POST /api/doors/{door_id}/confirm",
        "GET/POST /api/acoustic-links",
        "POST /api/room-pairs",
        "GET/POST /api/compliance-reports",
        "GET /api/compliance-reports/{report_id}",
        "GET /api/violations",
        "GET/POST /api/courses",
        "GET /api/courses/{course_id}",
        "POST /api/courses/{course_id}/accept",
        "POST /api/courses/{course_id}/cancel",
        "POST /api/courses/{course_id}/confirm-start",
        "POST /api/courses/{course_id}/confirm-transition",
        "POST /api/courses/{course_id}/confirm-end",
        "POST /api/plans/generate (aliases: /api/plans, /api/plans/solve, /api/schedule)",
        "GET /api/plans",
        "GET /api/plans/latest",
        "GET /api/plans/{plan_id}",
        "POST /api/plans/{plan_id}/validate",
        "GET /api/relocations/required",
        # Mobile equipment logistics (music_scheduler/logistics.py)
        "GET/POST /api/equipment",
        "GET /api/equipment/{equipment_id}",
        "GET/POST /api/transport-routes",
        "GET /api/deliveries (?status=&equipment_id=&plan_id=)",
        "GET /api/deliveries/current",
        "GET /api/deliveries/{delivery_id}",
        "POST /api/deliveries/{delivery_id}/depart (alias: /dispatch)",
        "POST /api/deliveries/{delivery_id}/sign (alias: /receive)",
        # Semester fee settlement (music_scheduler/billing.py)
        "GET  /api/billing",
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
        # Mid-term class-swap invitations (music_scheduler/swap.py)
        "GET  /api/swap",
        "GET/POST /api/swap/sessions",
        "GET  /api/swap/sessions/{session_id}",
        "GET  /api/swap/sessions/{session_id}/roster",
        "POST /api/swap/sessions/{session_id}/invitations",
        "GET/POST /api/swap/applications",
        "GET  /api/swap/applications/{application_id}",
        "POST /api/swap/applications/{application_id}/withdraw",
        "GET  /api/swap/invitations",
        "GET  /api/swap/invitations/{group_id}",
        "POST /api/swap/invitations/{group_id}/respond",
        "GET  /api/swap/events",
    ],
    "time_model": "All minute fields are integer minutes; use /api/clock for deterministic simulation.",
    "noise_model": "Energy levels are integers; directed transfer coefficients are exact rationals.",
    "logistics_model": (
        "Mobile equipment units are assigned per phase by the joint solver; "
        "deliveries chain one unit's uses along registered directed transport "
        "routes. Dispatched deliveries sign off with their original id and "
        "destination; un-dispatched instructions are replaced by replans."
    ),
    "billing_model": (
        "Integer fen; half-open [start,end) minutes; family subsidy allocated "
        "semester-wide in (start,course,phase,student) order; one immutable "
        "original bill per family/period; receipts/refunds settled per period."
    ),
    "swap_model": (
        "One mid-term swap campaign at a time: participating classes with "
        "fixed capacities and one switch minute; parents file one pending "
        "application per student; each invitation batch selects the largest "
        "simultaneously swappable set (registration order, then preference "
        "order; ring swaps allowed); a group closes only when every member "
        "agrees before its deadline and moves everyone at the switch minute."
    ),
}


def make_handler(service: Service) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "MusicRoomScheduler/1.0"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[http] {self.address_string()} - {fmt % args}\n")

        def _send_json(self, status: int, body: Any) -> None:
            data = json.dumps(body, ensure_ascii=False, indent=2, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,PATCH,OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type,Idempotency-Key")
            self.end_headers()
            self.wfile.write(data)

        def _send_error(self, exc: Exception) -> None:
            if isinstance(exc, ApiError):
                self._send_json(exc.status, exc.to_dict())
                return
            if isinstance(exc, (ValueError, json.JSONDecodeError)):
                self._send_json(400, {
                    "ok": False,
                    "error": {"code": "BAD_REQUEST", "message": str(exc)},
                })
                return
            traceback.print_exc()
            self._send_json(500, {
                "ok": False,
                "error": {"code": "INTERNAL_ERROR", "message": str(exc)},
            })

        def _read_payload(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b""
            if not raw:
                return {}
            try:
                value = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise ApiError(400, "INVALID_JSON", f"request body is not valid JSON: {exc}") from exc
            if not isinstance(value, dict):
                raise ApiError(400, "INVALID_BODY", "JSON request body must be an object")
            return value

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,PATCH,OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type,Idempotency-Key")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self._handle("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._handle("POST")

        def do_PATCH(self) -> None:  # noqa: N802
            self._handle("PATCH")

        def _handle(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            try:
                payload = self._read_payload() if method in {"POST", "PATCH"} else {}
                key = self.headers.get("Idempotency-Key")
                if not key and isinstance(payload, dict) and payload.get("request_id"):
                    key = f"request-id:{payload['request_id']}"
                # Billing writes require a business request number in the
                # domain payload; an Idempotency-Key header is accepted as it.
                if (key and isinstance(payload, dict)
                        and method == "POST" and not payload.get("request_id")):
                    payload["request_id"] = key
                cache_key = f"{method} {path}::{key}" if key else None

                def action() -> Any:
                    return dispatch(service, method, path, query, payload)

                if cache_key:
                    status, body = service.idempotent_call(cache_key, payload, action)
                else:
                    status = 200
                    body = action()
                self._send_json(status, body)
            except Exception as exc:  # noqa: BLE001 - boundary maps all errors
                self._send_error(exc)

    return Handler


def _q(query: dict[str, str], name: str, default: str | None = None) -> str | None:
    return query.get(name, default)


def dispatch(service: Service, method: str, path: str,
             query: dict[str, str], payload: dict[str, Any]) -> Any:
    # Accept common gateway-style aliases without requiring the /api prefix.
    if path.startswith("/v1/"):
        path = "/api/" + path[len("/v1/"):]
    elif (not path.startswith("/api/") and path not in {"/", "/api", "/health"}):
        first_segment = path.strip("/").split("/", 1)[0]
        if first_segment in {
            "courses", "classes", "rooms", "doors", "plans", "schedule",
            "scheduling", "compliance-reports", "reports", "violations",
            "clock", "demo", "acoustic-links", "room-pairs", "relocations",
            "solve", "billing", "equipment", "deliveries", "transport-routes",
            "swap",
        }:
            path = "/api" + path

    # Root and health -------------------------------------------------------
    if path == "/" or path == "/api":
        return {"ok": True, **API_CATALOG}
    if path == "/health":
        return {"ok": True, "service": "music-room-scheduler",
                "time_minute": service.now_minute(),
                "state_path": str(service.state_path)}

    # Clock and state -------------------------------------------------------
    if path == "/api/clock":
        if method == "GET":
            return service.get_clock()
        if method == "POST":
            return service.set_clock(payload)
    if path == "/api/state" and method == "GET":
        return service.snapshot()
    if path == "/api/demo/seed" and method == "POST":
        return service.seed_demo(payload)

    # Rooms -----------------------------------------------------------------
    if path == "/api/rooms":
        if method == "GET":
            return {"ok": True, "rooms": service.list_rooms()}
        if method == "POST":
            return {"ok": True, "room": service.create_room(payload)}
    match = re.fullmatch(r"/api/rooms/([^/]+)", path)
    if match:
        room_id = match.group(1)
        if method == "GET":
            return {"ok": True, "room": service.get_room(room_id)}
        if method == "PATCH":
            return {"ok": True, "room": service.update_room(room_id, payload)}

    # Doors -----------------------------------------------------------------
    if path == "/api/doors":
        if method == "GET":
            return {"ok": True, "doors": service.list_doors()}
        if method == "POST":
            return service.create_door(payload)
    match = re.fullmatch(r"/api/doors/([^/]+)/confirm", path)
    if match and method == "POST":
        return service.confirm_door(match.group(1), payload)
    match = re.fullmatch(r"/api/doors/([^/]+)", path)
    if match and method == "GET":
        return {"ok": True, "door": service.get_door(match.group(1))}

    # Acoustic links and room pairs -----------------------------------------
    if path == "/api/acoustic-links":
        if method == "GET":
            return {"ok": True, "acoustic_links": service.list_links()}
        if method == "POST":
            return {"ok": True, "acoustic_link": service.create_link(payload)}
    if path == "/api/room-pairs" and method == "POST":
        return service.create_room_pair(payload)

    # Compliance reports and violations ------------------------------------
    if path in {"/api/compliance-reports", "/api/acoustic-reports",
                "/api/insulation-reports", "/api/reports"}:
        if method == "GET":
            return {"ok": True, "reports": service.list_reports()}
        if method == "POST":
            return service.create_compliance_report(payload)
    match = re.fullmatch(
        r"/api/(?:compliance|acoustic|insulation)-reports/([^/]+)", path)
    if match and method == "GET":
        return {"ok": True, "report": service.get_report(match.group(1))}
    match = re.fullmatch(r"/api/reports/([^/]+)", path)
    if match and method == "GET":
        return {"ok": True, "report": service.get_report(match.group(1))}
    if path == "/api/violations" and method == "GET":
        return service.list_violations()

    # Courses ---------------------------------------------------------------
    if path == "/api/courses":
        if method == "GET":
            return {"ok": True, "courses": service.list_courses()}
        if method == "POST":
            return service.admit_course(payload)
    match = re.fullmatch(r"/api/courses/([^/]+)", path)
    if match and method == "GET":
        return {"ok": True, "course": service.get_course(match.group(1))}
    match = re.fullmatch(r"/api/courses/([^/]+)/(?:accept|admit)", path)
    if match and method == "POST":
        course = service.accept_course(match.group(1), payload)
        if payload.get("auto_plan", True) is False:
            return {"ok": True, **course, "course": course}
        options = dict(payload.get("plan_options") or {})
        if options.get("now") is None and payload.get("now") is not None:
            options["now"] = payload.get("now")
        plan = service.generate_plan(options)
        return {"ok": True, **course, "course": course, "plan": plan}
    match = re.fullmatch(r"/api/courses/([^/]+)/cancel", path)
    if match and method == "POST":
        return {"ok": True, "course": service.cancel_course(match.group(1), payload)}

    # Actual workflow confirmations, with /api/classes aliases --------------
    workflow_patterns = [
        (r"/api/courses/([^/]+)/confirm-start", "confirm_start"),
        (r"/api/courses/([^/]+)/start", "confirm_start"),
        (r"/api/classes/([^/]+)/start", "confirm_start"),
        (r"/api/courses/([^/]+)/confirm-transition", "confirm_transition"),
        (r"/api/courses/([^/]+)/transition", "confirm_transition"),
        (r"/api/classes/([^/]+)/transition", "confirm_transition"),
        (r"/api/courses/([^/]+)/confirm-end", "confirm_end"),
        (r"/api/courses/([^/]+)/end", "confirm_end"),
        (r"/api/classes/([^/]+)/end", "confirm_end"),
    ]
    if method == "POST":
        for pattern, operation in workflow_patterns:
            match = re.fullmatch(pattern, path)
            if match:
                return getattr(service, operation)(match.group(1), payload)

    # Plans -----------------------------------------------------------------
    if path in {"/api/plans", "/api/plans/generate", "/api/plans/solve",
                "/api/schedule", "/api/scheduling/solve", "/api/solve"} and method == "POST":
        return service.generate_plan(payload)
    if path == "/api/plans" and method == "GET":
        return {"ok": True, "plans": service.list_plans()}
    if path == "/api/plans/latest" and method == "GET":
        status_filter = _q(query, "status", "executable")
        return {"ok": True, "plan": service.latest_plan(status_filter)}
    match = re.fullmatch(r"/api/plans/([^/]+)/validate", path)
    if match and method == "POST":
        return service.validate_plan(match.group(1))
    match = re.fullmatch(r"/api/plans/([^/]+)", path)
    if match and method == "GET":
        return {"ok": True, "plan": service.get_plan(match.group(1))}

    if path == "/api/relocations/required" and method == "GET":
        try:
            plan = service.latest_plan("executable")
        except ApiError:
            result = service.generate_plan({"now": query.get("now")})
            return {
                "ok": True,
                "status": result.get("status"),
                "plan_id": result.get("plan_id"),
                "required_relocations": result.get("required_relocations", []),
                "relocation_advice": result.get("relocation_advice", []),
                "reasons": result.get("reasons", []),
            }
        return {
            "ok": True,
            "plan_id": plan["id"],
            "plan_status": plan.get("status"),
            "required_relocations": plan.get("required_relocations", []),
            "relocation_advice": plan.get("relocation_advice", []),
            "existing_violations": plan.get("existing_violations", []),
        }

    # ------------------------------------- mobile equipment logistics
    if path == "/api/equipment":
        if method == "GET":
            return {"ok": True, "equipment": service.list_equipment()}
        if method == "POST":
            return {"ok": True, "equipment": service.create_equipment(payload)}
    match = re.fullmatch(r"/api/equipment/([^/]+)", path)
    if match and method == "GET":
        return {"ok": True, "equipment": service.get_equipment(match.group(1))}

    if path == "/api/transport-routes":
        if method == "GET":
            return {"ok": True, "transport_routes": service.list_transport_routes()}
        if method == "POST":
            return service.upsert_transport_route(payload)

    if path == "/api/deliveries/current" and method == "GET":
        return service.current_instructions()
    if path == "/api/deliveries" and method == "GET":
        return service.list_deliveries(query)
    match = re.fullmatch(r"/api/deliveries/([^/]+)/(?:depart|dispatch)", path)
    if match and method == "POST":
        return service.depart_delivery(match.group(1), payload)
    match = re.fullmatch(r"/api/deliveries/([^/]+)/(?:sign|receive)", path)
    if match and method == "POST":
        return service.sign_delivery(match.group(1), payload)
    match = re.fullmatch(r"/api/deliveries/([^/]+)", path)
    if match and method == "GET":
        return service.get_delivery(match.group(1))

    # ------------------------------------------------- billing / settlement
    if path == "/api/billing" and method == "GET":
        return service.billing_overview()

    if path == "/api/billing/periods":
        if method == "GET":
            return service.billing_list_periods()
        if method == "POST":
            return service.billing_create_period(payload)

    if path == "/api/billing/families":
        if method == "GET":
            return service.billing_list_families()
        if method == "POST":
            return service.billing_create_family(payload)
    match = re.fullmatch(r"/api/billing/families/([^/]+)", path)
    if match and method == "GET":
        return service.billing_get_family(match.group(1))

    if path == "/api/billing/students":
        if method == "GET":
            return service.billing_list_students(query)
        if method == "POST":
            return service.billing_create_student(payload)

    if path == "/api/billing/enrollments":
        if method == "GET":
            return service.billing_list_enrollments()
        if method == "POST":
            return service.billing_create_enrollment(payload)

    if path in {"/api/billing/price-book", "/api/billing/course-prices"}:
        if method == "GET":
            return service.billing_list_price_book()
        if method == "POST":
            return service.billing_upsert_price(payload)

    if path == "/api/billing/attendance":
        if method == "GET":
            return service.billing_list_attendance(query)
        if method == "POST":
            return service.billing_upsert_attendance(payload)

    if path == "/api/billing/assessment" and method == "GET":
        return service.billing_assessment(query)
    if path == "/api/billing/ledger" and method == "GET":
        return service.billing_ledger(query)

    if path == "/api/billing/bills":
        if method == "GET":
            return service.billing_list_bills(query)
        if method == "POST":
            # REST-ish alias: creating a bill in the collection issues it.
            return service.billing_issue_bill(payload)
    if path == "/api/billing/bills/issue" and method == "POST":
        return service.billing_issue_bill(payload)
    match = re.fullmatch(r"/api/billing/bills/([^/]+)/reconciliation", path)
    if match and method == "GET":
        return service.billing_reconcile_bill(match.group(1))
    match = re.fullmatch(r"/api/billing/bills/([^/]+)", path)
    if match and method == "GET":
        return service.billing_get_bill(match.group(1))

    if path == "/api/billing/payments":
        if method == "GET":
            return service.billing_list_payments(query)
        if method == "POST":
            return service.billing_register_payment(payload)
    if path == "/api/billing/receipts" and method == "POST":
        return service.billing_register_receipt(payload)
    if path == "/api/billing/refunds" and method == "POST":
        return service.billing_register_refund(payload)

    if path == "/api/billing/events" and method == "GET":
        return service.billing_list_events(query)

    # ------------------------------------- mid-term class-swap invitations
    if path == "/api/swap" and method == "GET":
        return service.swap_overview()

    if path == "/api/swap/sessions":
        if method == "GET":
            return service.swap_list_sessions()
        if method == "POST":
            return service.swap_create_session(payload)
    match = re.fullmatch(r"/api/swap/sessions/([^/]+)/roster", path)
    if match and method == "GET":
        return service.swap_session_roster(match.group(1), query)
    match = re.fullmatch(r"/api/swap/sessions/([^/]+)/invitations", path)
    if match and method == "POST":
        return service.swap_issue_invitations(match.group(1), payload)
    match = re.fullmatch(r"/api/swap/sessions/([^/]+)", path)
    if match and method == "GET":
        return service.swap_get_session(match.group(1))

    if path == "/api/swap/applications":
        if method == "GET":
            return service.swap_list_applications(query)
        if method == "POST":
            return service.swap_create_application(payload)
    match = re.fullmatch(r"/api/swap/applications/([^/]+)/withdraw", path)
    if match and method == "POST":
        return service.swap_withdraw_application(match.group(1), payload)
    match = re.fullmatch(r"/api/swap/applications/([^/]+)", path)
    if match and method == "GET":
        return service.swap_get_application(match.group(1))

    if path == "/api/swap/invitations" and method == "GET":
        return service.swap_list_invitations(query)
    match = re.fullmatch(r"/api/swap/invitations/([^/]+)/respond", path)
    if match and method == "POST":
        return service.swap_respond_invitation(match.group(1), payload)
    match = re.fullmatch(r"/api/swap/invitations/([^/]+)", path)
    if match and method == "GET":
        return service.swap_get_invitation(match.group(1))

    if path == "/api/swap/events" and method == "GET":
        return service.swap_list_events(query)

    raise ApiError(404, "ROUTE_NOT_FOUND", f"no route for {method} {path}",
                   {"method": method, "path": path, "catalog": API_CATALOG["endpoints"]})


def create_server(host: str = "127.0.0.1", port: int = 8080,
                  state_path: str | os.PathLike[str] | None = None) -> ThreadingHTTPServer:
    service = Service(state_path)
    handler = make_handler(service)
    server = ThreadingHTTPServer((host, port), handler)
    server.service = service  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Local instrument-room noise scheduling HTTP service")
    parser.add_argument("--host", default=os.environ.get(
        "MUSIC_CENTER_HOST", os.environ.get("HOST", "127.0.0.1")))
    parser.add_argument("--port", type=int, default=int(os.environ.get(
        "MUSIC_CENTER_PORT", os.environ.get("PORT", "8080"))))
    parser.add_argument("--state", default=os.environ.get("MUSIC_CENTER_STATE"),
                        help="JSON state file (default: <project>/data/state.json)")
    parser.add_argument("--seed-demo", action="store_true",
                       help="load the built-in local demo model before serving")
    args = parser.parse_args(argv)

    service = Service(args.state)
    if args.seed_demo:
        service.seed_demo({})
    server = ThreadingHTTPServer((args.host, args.port), make_handler(service))
    print(f"Music room scheduler listening on http://{args.host}:{args.port}", flush=True)
    print(f"State file: {service.state_path}", flush=True)
    print("API catalog: GET /api", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nShutting down...", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
