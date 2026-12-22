"""Error types mapped onto Mima's predictable exit codes.

0 success, 1 runtime/validation error, 2 usage/CLI error, 3 not found,
4 conflict/safety refusal.
"""

from __future__ import annotations

from typing import Any


class MimaError(Exception):
    exit_code = 1
    code = "error"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        if code:
            self.code = code

    def to_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            err["details"] = self.details
        return {"ok": False, "exit_code": self.exit_code, "error": err}


class ValidationError(MimaError):
    exit_code = 1
    code = "validation_error"


class UsageError(MimaError):
    exit_code = 2
    code = "usage_error"


class NotFound(MimaError):
    exit_code = 3
    code = "not_found"


class Conflict(MimaError):
    exit_code = 4
    code = "conflict"


class SafetyRefusal(Conflict):
    code = "safety_refusal"


class ConfirmationRequired(Conflict):
    code = "confirmation_required"
