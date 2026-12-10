"""Exceptions for the Somnus local HTTP API client."""

from __future__ import annotations


class SomnusError(Exception):
    """Base exception for all Somnus local client errors."""


class SomnusConnectionError(SomnusError):
    """Raised when a network or connection error occurs."""


class SomnusTimeoutError(SomnusConnectionError):
    """Raised when a request to the pad times out."""


class SomnusWriteCancelledError(SomnusError):
    """Raised when an outstanding write is cancelled because its target may have changed."""


class SomnusRequestError(SomnusError):
    """Raised when the pad rejects a request with HTTP 400."""

    def __init__(self, message: str) -> None:
        """Initialize with the device error message."""
        self.message = message
        super().__init__(message)


class SomnusServerError(SomnusError):
    """Raised when the pad returns HTTP 500."""

    def __init__(self, message: str) -> None:
        """Initialize with the device error message."""
        self.message = message
        super().__init__(message)


class SomnusHTTPError(SomnusError):
    """Raised for unexpected non-200 HTTP responses."""

    def __init__(self, status: int, message: str = "") -> None:
        """Initialize with the HTTP status code and optional message."""
        self.status = status
        self.message = message
        detail = f"HTTP {status}: {message}" if message else f"HTTP {status}"
        super().__init__(detail)


class SomnusProtocolError(SomnusError):
    """Raised when the pad returns non-JSON or an unexpected payload shape."""


class SomnusValidationError(SomnusError, ValueError):
    """Raised when caller arguments fail client-side validation."""


class SomnusZoneModeError(SomnusValidationError):
    """Raised when a zone-2 write is attempted in single-zone mode."""
