"""Special Service Freight Co. of the Carolinas (SPEC) carrier package."""
from __future__ import annotations

from app.carriers.spec.config import SPEC_DEFINITION
from app.carriers.spec.mapper import build_spec_activity, parse_spec_response
from app.carriers.spec.scraper import SpecCarrier

__all__ = [
    "SPEC_DEFINITION",
    "SpecCarrier",
    "build_spec_activity",
    "parse_spec_response",
]
