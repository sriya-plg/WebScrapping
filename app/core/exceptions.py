"""Shared application exception hierarchy."""
from __future__ import annotations


class ChallengeError(RuntimeError):
    """Bot-check, Cloudflare, or reCAPTCHA challenge detected."""


class ScrapeConfigError(RuntimeError):
    """Required carrier selectors or response settings are invalid or incomplete."""
