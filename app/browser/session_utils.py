"""Shared browser-session helpers."""
from __future__ import annotations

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
