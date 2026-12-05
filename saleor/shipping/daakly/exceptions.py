"""Custom exceptions for Daakly shipping integration."""

from typing import Any


class DaaklyError(Exception):
    """Base exception for Daakly integration errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "daakly_error",
        status_code: int | None = None,
        request_id: str | None = None,
        details: Any = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.request_id = request_id
        self.details = details


class DaaklyConfigError(DaaklyError):
    """Raised when Daakly API key or sender settings are missing."""

    def __init__(self, message: str):
        super().__init__(message, code="daakly_not_configured")


class DaaklyAPIError(DaaklyError):
    """Raised when Daakly API returns an error envelope or unexpected response."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "daakly_api_error",
        status_code: int | None = None,
        request_id: str | None = None,
        details: Any = None,
    ):
        super().__init__(
            message,
            code=code,
            status_code=status_code,
            request_id=request_id,
            details=details,
        )
