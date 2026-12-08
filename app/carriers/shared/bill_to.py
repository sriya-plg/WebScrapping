"""Shared per-shipment billTo resolver for multi-account / billTo=0 carrier feeds."""
from __future__ import annotations

from app.models import TrackingJob


def resolve_job_bill_to(job: TrackingJob) -> int | str:
    """Resolve the authoritative TMS billTo for one tracking job.

    When a backend shipment row carries a positive/non-empty ``billTo`` (for example,
    carriers configured at ``billTo=0`` where ``GetCarrierShipmentDetails`` returns
    per-shipment ``billTo`` values), use the shipment's ``billTo``; otherwise fall
    back to ``job.carrier.bill_to``.
    """
    shipment_bill_to = getattr(job.shipment, "bill_to", None)
    if shipment_bill_to not in (None, "", 0, "0"):
        try:
            return int(shipment_bill_to)
        except (TypeError, ValueError):
            text = str(shipment_bill_to).strip()
            if text:
                return text
    return job.carrier.bill_to
