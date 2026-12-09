"""Special Service Freight Co. of the Carolinas (SPEC) TryPallet carrier scraper."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.carriers.spec.config import SPEC_DEFINITION
from app.carriers.spec.mapper import build_spec_activity, parse_spec_response
from app.carriers.trypallet.base import BaseTryPalletCarrier
from app.carriers.trypallet.mapper import normalize_reference
from app.models import TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

_WS_RX = re.compile(r"\s+")


class SpecCarrier(BaseTryPalletCarrier):
    """TryPallet scraper for Special Service Freight Co. of the Carolinas (SPEC / SSFH).

    Handles SPEC's mix of plain numeric (``139107381``, ``3049401``) and spaced
    station-prefixed (``DFW 139107426``) HAWBs, filters by company UUID across
    all SPEC contacts, and excludes ``LINE_HAUL``/``ORDER_CHARGES`` shipments.
    """

    definition = SPEC_DEFINITION

    def build_search_candidates(self, job: TrackingJob) -> list[str]:
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(value: str | None) -> None:
            collapsed = _WS_RX.sub(" ", str(value or "").strip())
            if not collapsed:
                return
            key = collapsed.casefold()
            if key not in seen:
                seen.add(key)
                candidates.append(collapsed)

        raw = str(job.search_value or "").strip()
        _add(raw)
        if raw and self.definition.station_prefix_strip:
            _add(normalize_reference(raw, strip_station_prefix=True))
        return candidates

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_spec_response(raw, job, carrier_code=self.code)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext | None = None,
        *,
        status: str | None = None,
        ml_start: datetime | None = None,
        ml_end: datetime | None = None,
        error_message: str | None = None,
    ) -> CarrierActivityPayload:
        return build_spec_activity(
            job,
            result,
            ctx,
            status=status,
            ml_start=ml_start,
            ml_end=ml_end,
            error_message=error_message,
        )
