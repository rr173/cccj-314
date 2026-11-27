"""Application errors, all mapped to a JSON envelope by ``main.py``.

Every refusal to issue or confirm a presentation permit is an expected,
client-facing outcome, not a server fault: the frontend falls back to the
ordinary page.  The ``code`` strings are stable for the frontend to branch on.
"""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    code = "error"
    status_code = 400

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        details: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        self.details = details


class NotFound(ApiError):
    code = "not_found"
    status_code = 404


class Conflict(ApiError):
    code = "conflict"
    status_code = 409


class Unauthorized(ApiError):
    code = "unauthorized"
    status_code = 401


class VisitorConflict(ApiError):
    """The visitor cannot be given a permit without colliding with an exposure."""

    code = "visitor_conflict"
    status_code = 409


class ExperimentPaused(ApiError):
    code = "experiment_paused"
    status_code = 409


class PermitRejected(ApiError):
    """The supplied permit is unusable for confirmation right now."""

    code = "permit_rejected"
    status_code = 409
