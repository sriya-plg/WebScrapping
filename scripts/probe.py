"""Live probe for one client, carrier, and PRO.

    python scripts/probe.py calix estes 1234567890 [--headed]
    python scripts/probe.py calix estes [--listen]

Uses the exact same carrier plugin, parser, and Pydantic TMS payload builder as the app.
"""
import argparse
import asyncio
import json
import pathlib
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app.backend.client import make_backend
from app.browser.factory import make_provider
from app.browser.session_utils import session_key
from app.carriers.registry import carrier_registry
from app.logging_setup import setup_logging
from app.models import ShipmentRef, TrackingJob
from app.settings import load_settings
from app.tms.payload import ActivityContext, backend_ml_status


def shape(value, depth=0):
    if isinstance(value, dict) and depth < 2:
        return {key: shape(item, depth + 1) for key, item in list(value.items())[:15]}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    return type(value).__name__


def find_carrier_config(configs, client: str, carrier_code: str, debug_dir: str):
    client_key = client.strip().casefold()
    carrier_key = carrier_code.strip().casefold()
    for config in configs:
        carrier = carrier_registry.create(config, debug_dir=debug_dir)
        if carrier is None:
            continue
        client_names = {str(config.bill_to).casefold()}
        if config.customer_name:
            client_names.add(config.customer_name.strip().casefold())
        carrier_names = {carrier.code.casefold(), config.carrier_code.strip().casefold()}
        carrier_names.update(alias.casefold() for alias in carrier.aliases)
        if client_key in client_names and carrier_key in carrier_names:
            return config, carrier
    return None, None


async def listen_for_responses(provider, carrier, config):
    session = await provider.open_session(session_key(carrier.client_name, carrier.code))
    try:
        await session.goto(carrier.tracking_url or config.tracking_url)

        async def wait_for_search():
            print("Browser open. Search the PRO, then press Enter here.")
            await asyncio.get_running_loop().run_in_executor(None, input)

        responses = await session.capture_all(wait_for_search, timeout_s=5, settle_s=2)
        for response in responses:
            print(f"\n[{response.status}] {response.url}")
            print("SHAPE:", json.dumps(shape(response.json)))
            print("JSON:", json.dumps(response.json, indent=2, default=str))
        await session.save_state()
    finally:
        await session.close()


async def probe(client: str, carrier_code: str, pro: str | None, headed: bool, listen: bool):
    settings = load_settings()
    setup_logging(settings.log_level, settings.log_format, settings.logs_dir)
    backend = make_backend(settings.backend)
    provider = None
    try:
        configs = await backend.get_carrier_configs()
        config, carrier = find_carrier_config(configs, client, carrier_code, settings.debug_dir)
        if config is None or carrier is None:
            raise SystemExit(
                f"No backend carrier configuration matched client={client!r}, carrier={carrier_code!r}"
            )
        if not (carrier.tracking_url or config.tracking_url):
            raise SystemExit(f"No tracking URL is configured for {client}/{carrier_code}")

        browser_cfg = carrier.browser_config
        if headed or listen:
            browser_cfg = browser_cfg.model_copy(update={"headless": False})
        provider = make_provider(browser_cfg, settings.browser_state_dir)

        if listen:
            await listen_for_responses(provider, carrier, config)
            return
        if not pro:
            raise SystemExit("A PRO number is required unless --listen is used")

        print(
            "CARRIER:",
            {
                "code": carrier.code,
                "engine": browser_cfg.engine,
                "batch_size": carrier.definition.batch_size,
            },
        )
        shipment = ShipmentRef(housebill="", proNumber=pro, vendorId=config.carrier_code)
        job = TrackingJob(
            carrier=config,
            shipment=shipment,
            search_by="proNumber",
            search_value=pro,
        )

        started = datetime.now(timezone.utc)
        scraped = await carrier.track_batch(provider, [job])
        ended = datetime.now(timezone.utc)
        raw = scraped.received.get(pro)
        if raw is None:
            print(
                "SCRAPE:",
                json.dumps(
                    {
                        "outcome": scraped.outcomes.get(pro),
                        "summary": scraped.summaries.get(pro, {}),
                        "errors": scraped.errors,
                    },
                    indent=2,
                    default=str,
                ),
            )
            raise SystemExit(f"No carrier JSON captured for PRO {pro}")

        print("\nRAW:", json.dumps(raw, indent=2, default=str))
        result = carrier.parse_response(raw, job)
        print("\nNORMALIZED:", result.model_dump_json(exclude={"raw"}, indent=2))
        ctx = ActivityContext(
            outcome="found",
            ml_start=started,
            ml_end=ended,
            ml_status=backend_ml_status("ok"),
            ml_log="probe",
            summary=scraped.summaries.get(pro, {}),
        )
        payload = carrier.build_activity_payload(job, result, ctx).to_wire_dict()
        print("\nPAYLOAD:", json.dumps(payload, indent=2, default=str))
    finally:
        if provider is not None:
            await provider.close()
        await backend.close()


def main():
    parser = argparse.ArgumentParser(description="Probe one carrier tracking response.")
    parser.add_argument("client")
    parser.add_argument("carrier")
    parser.add_argument("pro", nargs="?")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--listen", action="store_true")
    args = parser.parse_args()
    asyncio.run(probe(args.client, args.carrier, args.pro, args.headed, args.listen))


if __name__ == "__main__":
    main()
