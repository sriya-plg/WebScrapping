"""Self-contained East Coast Logistics (TryPallet) carrier plugin."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.carriers.east.config import EAST_DEFINITION
from app.carriers.east.mapper import build_east_activity, parse_east_response
from app.carriers.trypallet.base import BaseTryPalletCarrier
from app.carriers.trypallet.config import TryPalletCarrierDefinition
from app.models import TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

_SEP_RX = re.compile(r"[\s-]+")


class EastCarrier(BaseTryPalletCarrier):
    """East Coast Logistics carrier on TryPallet.

    EAST HAWBs are clean numeric references (e.g. ``23707161``, ``23705774``, ``439922``)
    and orders contain only ``REGULAR`` shipments where ``TRANSFER`` stops may carry blank
    addresses ``""`` (filtered out automatically so real ``PICKUP``/``DELIVERY`` stops win).
    """

    definition: TryPalletCarrierDefinition = EAST_DEFINITION

    def build_search_candidates(self, job: TrackingJob) -> list[str]:
        """Include raw, station-stripped, and separator-cleaned numeric HAWB candidates."""
        candidates = super().build_search_candidates(job)
        seen = {c.casefold() for c in candidates}
        for base in list(candidates):
            compact = _SEP_RX.sub("", base)
            if compact and compact.casefold() not in seen:
                seen.add(compact.casefold())
                candidates.append(compact)
        return candidates

    def parse_order_response(
        self,
        order_data: dict[str, Any],
        job: TrackingJob,
        *,
        eta_data: dict[str, Any] | None = None,
        documents: list[dict[str, Any]] | None = None,
    ) -> TrackingResult:
        return parse_east_response(
            order_data,
            job,
            carrier_code=self.code,
            eta_data=eta_data,
            documents=documents,
        )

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
        return build_east_activity(
            job,
            result,
            ctx,
            status=status,
            ml_start=ml_start,
            ml_end=ml_end,
            error_message=error_message,
        )


__all__ = ["EastCarrier"]
