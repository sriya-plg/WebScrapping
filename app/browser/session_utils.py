"""Shared browser-session helpers."""
from __future__ import annotations

import os

DEFAULT_CONSENT_SELECTORS = (
    "#onetrust-reject-all-handler",
    "#CybotCookiebotDialogBodyButtonDecline",
    "button:has-text('Reject All')",
    "button:has-text('Reject all')",
    "button:has-text('Decline')",
    "button:has-text('Do Not Sell')",
    "button:has-text('Do not sell')",
)


def session_key(client: str, carrier_code: str) -> str:
    """Storage-state file key for one client/carrier session."""
    return f"{client}_{carrier_code}"


def resolve_headless(configured: bool) -> bool:
    """Resolve effective headless mode from env overrides, display availability, and config."""
    env_headless = os.environ.get("BROWSER_HEADLESS") or os.environ.get("HEADLESS")
    if env_headless is not None:
        return env_headless.strip().lower() in ("true", "1", "yes")
    if os.name == "posix" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return True
    return configured
