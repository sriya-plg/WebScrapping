"""Self-contained Baton Rouge Cargo (TryPallet) carrier plugin."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.carriers.bato.config import BATO_DEFINITION
from app.carriers.bato.mapper import build_bato_activity, parse_bato_response
from app.carriers.trypallet.base import BaseTryPalletCarrier
from app.carriers.trypallet.config import TryPalletCarrierDefinition
from app.models import TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

_SEP_RX = re.compile(r"[\s-]+")


class BatoCarrier(BaseTryPalletCarrier):
    """Baton Rouge Cargo carrier on TryPallet.

    Handles BATO-specific TryPallet traits:
      - Unspaced station-prefixed HAWBs (e.g. ``DFW23706511``) alongside plain numeric HAWBs
      - Trailing space in TryPallet's raw company name (``"Baton Rouge Cargo "``), scoped
        reliably by ``company_uuid`` across both ``PEGASUS`` and ``ETrac`` contacts
      - ``leg.status == "CREATED"`` even when ``endStop.status == "COMPLETED"``
      - ``LINE_HAUL`` / ``ORDER_CHARGES`` filtering on multi-shipment orders
    """

    definition: TryPalletCarrierDefinition = BATO_DEFINITION

    def build_search_candidates(self, job: TrackingJob) -> list[str]:
        """Generate raw, station-stripped, and unspaced HAWB candidates (e.g. ``DFW 23706511`` -> ``23706511``, ``DFW23706511``)."""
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
        return parse_bato_response(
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
        return build_bato_activity(
            job,
            result,
            ctx,
            status=status,
            ml_start=ml_start,
            ml_end=ml_end,
            error_message=error_message,
        )


__all__ = ["BatoCarrier"]
