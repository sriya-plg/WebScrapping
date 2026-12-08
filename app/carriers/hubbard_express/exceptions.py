"""Typed exception hierarchy for Hubbard Express Air Freight (e-Courier)."""
from __future__ import annotations

from app.core.exceptions import ChallengeError


class HubbardExpressError(RuntimeError):
    """Base exception for Hubbard Express tracking failures."""


class HubbardValidationError(HubbardExpressError):
    """Raised when required tracking inputs (order number or ZIP) are missing or invalid."""


class HubbardOrderNumberRequiredError(HubbardValidationError):
    """Raised when an order number is missing or empty."""


class HubbardZipRequiredError(HubbardValidationError):
    """Raised when guest tracking requires a destination ZIP code that was not provided."""


class HubbardAuthError(HubbardExpressError):
    """Raised when authentication is required, credentials are invalid, or session expired."""


class HubbardChallengeError(ChallengeError, HubbardExpressError):
    """Raised when Cloudflare Turnstile or Google reCAPTCHA blocks automated access."""


class HubbardTimeoutError(HubbardExpressError, TimeoutError):
    """Raised when a Hubbard Express e-Courier API request times out."""


class HubbardNetworkError(HubbardExpressError):
    """Raised when a network/transport error occurs communicating with e-Courier."""
