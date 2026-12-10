"""Domain exceptions for TeleCopy."""

from __future__ import annotations


class RateLimitAbortError(RuntimeError):
    """Raised when rate limiting exceeds the configured maximum wait threshold."""


class FatalCopyError(RuntimeError):
    """Raised on destination/session errors that make further copying impossible."""


class PermanentItemError(RuntimeError):
    """Raised when a specific message or batch cannot be forwarded."""


class TransientCopyError(RuntimeError):
    """Raised when transient errors exhaust retry attempts."""
