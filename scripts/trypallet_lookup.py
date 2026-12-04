"""Run a TryPallet order lookup from the terminal and save JSON output to disk.

Examples:
    .\\.venv\\Scripts\\python.exe scripts/trypallet_lookup.py 85615606
    .\\.venv\\Scripts\\python.exe scripts/trypallet_lookup.py 85615606 --carrier EAST
    .\\.venv\\Scripts\\python.exe scripts/trypallet_lookup.py 85615606 --output app/runtime/output/85615606.json
    .\\.venv\\Scripts\\python.exe scripts/trypallet_lookup.py 85615606 --carrier EAST --payload-only

Uses the exact same carrier plugins, parser, and 16-key TMS payload builder as the application.
Credentials are resolved from environment variables / `.env` (`TRYPALLET_USERNAME`, `TRYPALLET_PASSWORD`).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.browser.factory import make_provider
from app.browser.session_utils import session_key
from app.carriers.registry import carrier_registry
from app.carriers.trypallet.base import BaseTryPalletCarrier
from app.models import CarrierConfig, ShipmentRef, TrackingJob
from app.settings import load_settings
from app.tms.payload import ActivityContext, backend_ml_status

DEFAULT_TRACKING_URL = "https://app.trypallet.com/customer-portal/orders/all"
DEFAULT_OUTPUT_DIR = Path("app/runtime/output")


def _enabled_trypallet_classes() -> list[type[BaseTryPalletCarrier]]:
    return [
        cls
        for cls in carrier_registry.all_classes()
        if isinstance(cls, type) and issubclass(cls, BaseTryPalletCarrier)
    ]


def _safe_filename_part(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", value.strip()).strip("_")
    return cleaned or "lookup"


def _default_output_path(numbers: list[str], carrier_arg: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    label = _safe_filename_part("_".join(numbers[:3]))
    if len(numbers) > 3:
        label = f"{label}_plus{len(numbers) - 3}"
    carrier_tag = _safe_filename_part(carrier_arg.upper())
    return DEFAULT_OUTPUT_DIR / f"trypallet_{carrier_tag}_{label}_{stamp}.json"


def _make_config(code: str, bill_to: int, search_by: str) -> CarrierConfig:
    return CarrierConfig(
        id=0,
        carrierName=code,
        carrierCode=code,
        trackingUrl=DEFAULT_TRACKING_URL,
        billTo=bill_to,
        customerName="cli",
        isActive=True,
        searchBy=search_by,
    )


def _make_job(config: CarrierConfig, number: str, search_by: str) -> TrackingJob:
    shipment = ShipmentRef(
        housebill=number,
        proNumber=number,
        vendorId=number if search_by == "vendorId" else "",
        carrierCode=config.carrier_code,
    )
    return TrackingJob(
        carrier=config,
        shipment=shipment,
        search_by=search_by,
        search_value=number,
    )


async def lookup_numbers(
    numbers: list[str],
    *,
    carrier_arg: str,
    bill_to: int,
    search_by: str,
    headed: bool,
    payload_only: bool,
) -> list[dict[str, Any]]:
    settings = load_settings()
    state_dir = Path(settings.browser_state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    shared_state = state_dir / "trypallet_cli_shared.json"

    enabled_classes = _enabled_trypallet_classes()
    enabled_codes = [cls.definition.code for cls in enabled_classes]
    if not enabled_classes:
        raise SystemExit(
            "No TryPallet carriers are currently enabled "
            "(check TRYPALLET_ENABLED_CARRIERS in .env)."
        )

    carrier_upper = carrier_arg.strip().upper()
    if carrier_upper == "ALL":
        # Deduplicate by TryPallet company_uuid so aliases/station codes sharing one TryPallet
        # company (e.g. AIRP-LMT and AIRP-EUF) are not queried redundantly during ALL lookup.
        target_carriers: list[str] = []
        seen_companies: set[str] = set()
        for cls in enabled_classes:
            comp_key = (
                cls.definition.company_uuid.strip().lower()
                or cls.definition.company_name.strip().lower()
                or cls.definition.code
            )
            if comp_key in seen_companies:
                continue
            seen_companies.add(comp_key)
            target_carriers.append(cls.definition.code)
    else:
        resolved_cls = carrier_registry.resolve_class(carrier_upper)
        if resolved_cls is None or not issubclass(resolved_cls, BaseTryPalletCarrier):
            raise SystemExit(
                f"Unsupported or disabled TryPallet carrier {carrier_arg!r}. "
                f"Enabled TryPallet carriers: {', '.join(enabled_codes)}, or ALL."
            )
        target_carriers = [resolved_cls.definition.code]

    pending = [n.strip() for n in numbers if n.strip()]
    if not pending:
        raise SystemExit("At least one order / HAWB / PRO number is required.")

    results_by_number: dict[str, dict[str, Any]] = {}
    remaining = list(pending)

    for code in target_carriers:
        if not remaining:
            break

        config = _make_config(code, bill_to=bill_to, search_by=search_by)
        carrier = carrier_registry.create(config, debug_dir=settings.debug_dir)
        if carrier is None:
            raise SystemExit(
                f"Carrier {code!r} is not registered in app/carriers/registry.py "
                f"(registered: {', '.join(carrier_registry.codes())})."
            )

        per_carrier_state = state_dir / f"{session_key(carrier.client_name, carrier.code)}.json"
        if shared_state.exists() and not per_carrier_state.exists():
            shutil.copy2(shared_state, per_carrier_state)

        browser_cfg = carrier.browser_config
        if headed:
            browser_cfg = browser_cfg.model_copy(update={"headless": False})

        jobs = [_make_job(config, num, search_by) for num in remaining]
        provider = make_provider(browser_cfg, str(state_dir))
        try:
            started = datetime.now(timezone.utc)
            batch = await carrier.track_batch(provider, jobs)
            ended = datetime.now(timezone.utc)
        finally:
            await provider.close()

        if per_carrier_state.exists():
            shutil.copy2(per_carrier_state, shared_state)

        batch_error = batch.error_message or batch.first_error
        if not batch_error and batch.errors:
            batch_error = "; ".join(
                f"{e.get('type', 'error')}: {e.get('message', '')}".strip(": ")
                for e in batch.errors
            )

        next_remaining: list[str] = []
        for job in jobs:
            num = job.search_value
            outcome = batch.outcomes.get(num)
            raw = batch.received.get(num)
            if outcome == "found" and raw is not None:
                parsed = carrier.parse_response(raw, job)
                ctx = ActivityContext(
                    outcome="ok",
                    ml_start=started,
                    ml_end=ended,
                    ml_status=backend_ml_status("ok"),
                    ml_log="Tracking lookup succeeded",
                    summary=batch.summaries.get(num, {}),
                )
                wire_payload = carrier.build_activity_payload(job, parsed, ctx).to_wire_dict()
                if payload_only:
                    results_by_number[num] = wire_payload
                else:
                    results_by_number[num] = {
                        "matched_carrier_code": code,
                        "tms_wire_payload": wire_payload,
                        "tracking_result": json.loads(parsed.model_dump_json(exclude={"raw"})),
                        "trypallet_summary": parsed.raw,
                    }
            elif batch_error:
                raise SystemExit(f"TryPallet lookup failed for {code}: {batch_error}")
            else:
                next_remaining.append(num)
        remaining = next_remaining

    # Record not_found payloads for any unmatched numbers.
    now = datetime.now(timezone.utc)
    fallback_code = target_carriers[0]
    fallback_cfg = _make_config(fallback_code, bill_to=bill_to, search_by=search_by)
    fallback_carrier = carrier_registry.create(fallback_cfg, debug_dir=settings.debug_dir)
    assert fallback_carrier is not None
    for num in remaining:
        job = _make_job(fallback_cfg, num, search_by)
        ctx = ActivityContext(
            outcome="not_found",
            ml_start=now,
            ml_end=now,
            ml_status=backend_ml_status("not_found"),
            ml_log=f"Order not found across {', '.join(target_carriers)}",
            ml_error="shipment not found on TryPallet",
        )
        wire_payload = fallback_carrier.build_activity_payload(job, None, ctx).to_wire_dict()
        if payload_only:
            results_by_number[num] = wire_payload
        else:
            results_by_number[num] = {
                "matched_carrier_code": None,
                "searched_carriers": target_carriers,
                "tms_wire_payload": wire_payload,
                "tracking_result": None,
                "trypallet_summary": None,
            }

    return [results_by_number[num] for num in pending]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Look up TryPallet shipment(s) via SPEC/AIRP/EAST/BATO and save JSON output."
    )
    parser.add_argument(
        "numbers",
        nargs="+",
        help="One or more HAWB / PRO / reference numbers to search.",
    )
    parser.add_argument(
        "--carrier",
        default="ALL",
        help="Carrier code (e.g. SPEC-MCO, BATO-BTR, AIRP-LMT, AIRP-EUF, EAST-BDL, or ALL; default: ALL).",
    )
    parser.add_argument(
        "--bill-to",
        type=int,
        default=0,
        help="Optional PLG billTo integer for the TMS payload (default: 0).",
    )
    parser.add_argument(
        "--search-by",
        choices=("housebill", "proNumber", "vendorId"),
        default="housebill",
        help="Reference type field (default: housebill).",
    )
    parser.add_argument(
        "--output",
        "-o",
        type=Path,
        default=None,
        help="Output JSON file path (default: app/runtime/output/trypallet_<carrier>_<num>_<ts>.json).",
    )
    parser.add_argument(
        "--payload-only",
        action="store_true",
        help="Output only the strict 16-key TMS AddCarrierActivity JSON payload.",
    )
    parser.add_argument(
        "--headed",
        action="store_true",
        help="Run Chromium visibly instead of headless.",
    )
    args = parser.parse_args()

    results = asyncio.run(
        lookup_numbers(
            args.numbers,
            carrier_arg=args.carrier,
            bill_to=args.bill_to,
            search_by=args.search_by,
            headed=args.headed,
            payload_only=args.payload_only,
        )
    )
    output_data: Any = results[0] if len(results) == 1 else results
    rendered = json.dumps(output_data, indent=2, default=str)

    output_path = args.output or _default_output_path(args.numbers, args.carrier)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(rendered + "\n", encoding="utf-8")

    print(rendered)
    print(f"\nSaved output to: {output_path.resolve()}", file=sys.stderr)


if __name__ == "__main__":
    main()
