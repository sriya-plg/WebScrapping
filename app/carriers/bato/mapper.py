"""Pure Python Baton Rouge Cargo (TryPallet) JSON -> TrackingResult -> TMS payload mapping."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from app.carriers.bato.config import BATO_DEFINITION
from app.carriers.trypallet.mapper import (
    build_trypallet_activity,
    parse_trypallet_order,
)
from app.models import TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload


def parse_bato_response(
    raw: Any,
    job: TrackingJob,
    *,
    carrier_code: str | None = None,
    eta_data: dict[str, Any] | None = None,
    documents: list[dict[str, Any]] | None = None,
) -> TrackingResult:
    """Parse a raw Baton Rouge Cargo TryPallet payload (order dict or bundle) into ``TrackingResult``."""
    resolved_code = carrier_code or BATO_DEFINITION.code
    if raw is None or raw == [] or raw == {}:
        return TrackingResult(
            reference=job.search_value,
            ref_type="PRO",
            carrier_code=resolved_code,
            bill_to=str(job.carrier.bill_to or ""),
            status="UNKNOWN",
            delivered=False,
            events=[],
            raw={"order": None, "not_found": True},
        )

    order_data: dict[str, Any]
    resolved_eta = eta_data
    resolved_docs = documents

    if isinstance(raw, list) and raw and isinstance(raw[0], Mapping):
        order_data = dict(raw[0])
    elif isinstance(raw, Mapping):
        if "order" in raw and (isinstance(raw.get("order"), Mapping) or raw.get("order") is None):
            nested = raw.get("order")
            if not isinstance(nested, Mapping) or not nested:
                return TrackingResult(
                    reference=job.search_value,
                    ref_type="PRO",
                    carrier_code=resolved_code,
                    bill_to=str(job.carrier.bill_to or ""),
                    status="UNKNOWN",
                    delivered=False,
                    events=[],
                    raw={"order": None, "not_found": True},
                )
            order_data = dict(nested)
            if resolved_eta is None and isinstance(raw.get("eta"), Mapping):
                resolved_eta = dict(raw["eta"])
            if resolved_docs is None and isinstance(raw.get("documents"), list):
                resolved_docs = list(raw["documents"])
        else:
            order_data = dict(raw)
    else:
        return TrackingResult(
            reference=job.search_value,
            ref_type="PRO",
            carrier_code=resolved_code,
            bill_to=str(job.carrier.bill_to or ""),
            status="UNKNOWN",
            delivered=False,
            events=[],
            raw={"order": None, "not_found": True},
        )

    return parse_trypallet_order(
        order_data,
        reference=job.search_value,
        carrier_code=resolved_code,
        bill_to=str(job.carrier.bill_to or ""),
        ref_type="PRO",
        default_timezone=BATO_DEFINITION.default_timezone,
        order_status_map=BATO_DEFINITION.order_status_map or None,
        detailed_status_map=BATO_DEFINITION.detailed_status_map or None,
        eta_data=resolved_eta,
        documents=resolved_docs,
    )


def build_bato_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext | None = None,
    *,
    status: str | None = None,
    ml_start: datetime | None = None,
    ml_end: datetime | None = None,
    error_message: str | None = None,
) -> CarrierActivityPayload:
    """Build a validated 16-key TMS ``CarrierActivityPayload`` for Baton Rouge Cargo."""
    return build_trypallet_activity(
        job,
        result,
        ctx,
        status=status,
        ml_start=ml_start,
        ml_end=ml_end,
        error_message=error_message,
    )


__all__ = ["build_bato_activity", "parse_bato_response"]
