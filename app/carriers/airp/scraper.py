"""Airport Drayage (AIRP) TryPallet carrier scraper."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.carriers.airp.config import (
    AIRP_DEFINITION,
    AIRP_EUF_DEFINITION,
    AIRP_LMT_DEFINITION,
)
from app.carriers.airp.mapper import build_airp_activity, parse_airp_response
from app.carriers.trypallet.base import BaseTryPalletCarrier
from app.carriers.trypallet.mapper import normalize_reference
from app.models import TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

_WS_RX = re.compile(r"\s+")


class AirpLmtCarrier(BaseTryPalletCarrier):
    """TryPallet scraper for Airport Drayage (AIRP-LMT / ATJD).

    Handles AIRP's spaced station-prefixed HAWBs (``DFW 23707228``), strict
    trailing-letter suffix collision tie-breaking (``139112200`` -> ``DFW 139112200``,
    never ``DFW 139112200A``), ``leg.status == "CREATED"`` on completed stops,
    and ``LINE_HAUL``/``ORDER_CHARGES`` filtering.
    """

    definition = AIRP_LMT_DEFINITION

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
        return parse_airp_response(raw, job, carrier_code=self.code)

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
        return build_airp_activity(
            job,
            result,
            ctx,
            status=status,
            ml_start=ml_start,
            ml_end=ml_end,
            error_message=error_message,
        )


class AirpEufCarrier(AirpLmtCarrier):
    """TryPallet scraper for Airport Drayage (AIRP-EUF)."""

    definition = AIRP_EUF_DEFINITION


# Backward-compatible class alias
AirpCarrier = AirpLmtCarrier
