"""Pure Python SPEC (TryPallet) JSON -> TrackingResult -> CarrierActivityPayload mapping."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from app.carriers.spec.config import SPEC_DEFINITION
from app.carriers.trypallet.mapper import build_trypallet_activity, parse_trypallet_order
from app.models import TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload


def parse_spec_response(
    raw: Any,
    job: TrackingJob,
    *,
    carrier_code: str | None = None,
) -> TrackingResult:
    """Parse a captured SPEC TryPallet envelope or order dict into ``TrackingResult``."""
    resolved_code = carrier_code or SPEC_DEFINITION.code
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

    if isinstance(raw, list) and raw and isinstance(raw[0], Mapping):
        return parse_spec_response(dict(raw[0]), job, carrier_code=resolved_code)

    if isinstance(raw, Mapping):
        if "order" in raw:
            order_data = raw.get("order")
            if not isinstance(order_data, Mapping) or not order_data:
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
            eta_raw = raw.get("eta")
            docs_raw = raw.get("documents")
            return parse_trypallet_order(
                dict(order_data),
                reference=job.search_value,
                carrier_code=resolved_code,
                bill_to=str(job.carrier.bill_to or ""),
                ref_type="PRO",
                default_timezone=SPEC_DEFINITION.default_timezone,
                order_status_map=SPEC_DEFINITION.order_status_map,
                detailed_status_map=SPEC_DEFINITION.detailed_status_map,
                eta_data=dict(eta_raw) if isinstance(eta_raw, Mapping) else None,
                documents=list(docs_raw) if isinstance(docs_raw, list) else None,
            )

        return parse_trypallet_order(
            dict(raw),
            reference=job.search_value,
            carrier_code=resolved_code,
            bill_to=str(job.carrier.bill_to or ""),
            ref_type="PRO",
            default_timezone=SPEC_DEFINITION.default_timezone,
            order_status_map=SPEC_DEFINITION.order_status_map,
            detailed_status_map=SPEC_DEFINITION.detailed_status_map,
        )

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


def build_spec_activity(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext | None = None,
    *,
    status: str | None = None,
    ml_start: datetime | None = None,
    ml_end: datetime | None = None,
    error_message: str | None = None,
) -> CarrierActivityPayload:
    """Build a validated 16-key TMS ``CarrierActivityPayload`` for SPEC."""
    return build_trypallet_activity(
        job,
        result,
        ctx,
        status=status,
        ml_start=ml_start,
        ml_end=ml_end,
        error_message=error_message,
    )
