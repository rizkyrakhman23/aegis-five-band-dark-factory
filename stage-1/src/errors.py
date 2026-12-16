"""The one exception the service raises to refuse a request, and its wire shape."""
from __future__ import annotations


class ApiError(Exception):
    """A refusal with the status and code the specification names."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(message or code)
        self.status, self.code, self.message = status, code, message or code

    def body(self) -> dict:
        """The `{"error": {...}}` document of spec section 4."""
        return {"error": {"code": self.code, "message": self.message}}


def validation(message: str) -> ApiError:
    """`422 validation_failed`."""
    return ApiError(422, "validation_failed", message)


def not_found(message: str = "not found") -> ApiError:
    """`404 not_found`."""
    return ApiError(404, "not_found", message)


def conflict(code: str, message: str = "") -> ApiError:
    """`409 <code>`."""
    return ApiError(409, code, message)
