"""Compatibility re-export; canonical exceptions live in ``app.exceptions``."""
from app.exceptions import ChallengeError, ScrapeConfigError

__all__ = ["ChallengeError", "ScrapeConfigError"]
