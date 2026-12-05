"""HTTP/domain errors."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
            },
        }
        if self.details:
            body["error"]["details"] = self.details
        return body


class NotFound(ApiError):
    def __init__(self, resource: str, resource_id: str):
        super().__init__(
            404,
            "NOT_FOUND",
            f"{resource} not found: {resource_id}",
            {"resource": resource, "id": resource_id},
        )


class Conflict(ApiError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(409, code, message, details)


class BadRequest(ApiError):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(400, "BAD_REQUEST", message, details)
