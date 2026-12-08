"""Typed planning helper for API intake; scraper execution remains in the existing runner."""
from __future__ import annotations

from app.logging_setup import classify_failure, log_scrape
from app.models import CarrierConfig, TrackingJob


async def build_jobs(backend, include_config=None, on_empty=None) -> dict[str, dict[str, list[TrackingJob]]]:
    """Fetch active carrier shipments and group jobs by customer then carrier.

    Shipment failures are isolated to their carrier group. This is the single production
    intake path; scraping, mapping, and backend delivery follow in the Runner.
    """
    configs = await backend.get_carrier_configs()
    grouped: dict[str, dict[str, list[TrackingJob]]] = {}
    groups: dict[tuple[int, str], CarrierConfig] = {}
    for config in configs:
        if not config.is_active:
            continue
        if include_config is not None and not include_config(config):
            continue
        groups.setdefault((config.bill_to, config.carrier_code), config)
    for (bill_to, carrier_code), config in groups.items():
        try:
            shipments = await backend.get_shipments(bill_to, carrier_code)
        except Exception as exc:
            log_scrape(
                carrier=carrier_code,
                pro="-",
                housebill="-",
                outcome="ERROR",
                failure_kind=classify_failure(exc),
                reason=f"backend shipment intake failed ({type(exc).__name__}: {exc})",
            )
            continue
        search_by = config.search_by or "proNumber"
        seen: set[str] = set()
        customer = config.customer_name or str(bill_to)
        carrier_jobs = grouped.setdefault(customer, {}).setdefault(carrier_code, [])
        job_count_before = len(carrier_jobs)
        skipped = 0
        for shipment in shipments:
            value = str(getattr(shipment, {"proNumber": "pro_number", "housebill": "housebill",
                                           "vendorId": "vendor_id"}.get(search_by, "pro_number"), "") or "").strip()
            key = value.casefold()
            if not value or key in seen:
                skipped += 1
                continue
            seen.add(key)
            carrier_jobs.append(TrackingJob(carrier=config, shipment=shipment,
                                            search_by=search_by, search_value=value))
        if len(carrier_jobs) == job_count_before and on_empty is not None:
            on_empty(config)
    return grouped
