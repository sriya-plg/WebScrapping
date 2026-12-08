"""Carrier-agnostic orchestration: backend intake -> carrier scrape -> Pydantic TMS publish."""
from __future__ import annotations

import asyncio
import time
import uuid

from app.browser.session_utils import resolve_headless
from app.carriers.base import BaseCarrier
from app.carriers.registry import CarrierRegistry, carrier_registry
from app.core.intake import build_jobs
from app.core.publisher import publish_batch
from app.logging_setup import (
    carrier_var,
    classify_failure,
    client_var,
    log_lifecycle,
    log_scrape,
    log_website,
    register_secret,
    run_file_logger,
    run_id_var,
)
from app.models import CarrierConfig


def _effective_headless(carrier: BaseCarrier) -> bool:
    return resolve_headless(carrier.browser_config.headless)


class Runner:
    """Runs backend intake, dispatches each carrier plugin, and publishes TMS updates.

    Browser execution defaults to strictly sequential (``max_concurrent_carriers=1``) and
    automatically forces sequential mode when any carrier runs headed. If raised >1 in
    headless mode, per-carrier locks still guarantee two accounts for the same carrier
    never hit that carrier website simultaneously.
    """

    def __init__(self, services, registry: CarrierRegistry = carrier_registry):
        self.sv = services
        self.registry = registry
        self._run_lock = asyncio.Lock()
        self._last_run: dict[tuple[str, str, int], float] = {}  # process-local schedule gate
        self.last_results: list[dict] = []
        self.last_log_file = None

    def _due(self, config: CarrierConfig, carrier: BaseCarrier, force: bool) -> bool:
        if force:
            return True
        frequency = float(config.processing_frequency or 0)
        if frequency <= 0:
            return True
        cfg_key = (carrier.client_name, config.carrier_code.upper(), int(config.bill_to))
        last = self._last_run.get(cfg_key)
        if last is None:
            last = self._last_run.get((carrier.client_name, carrier.code, int(config.bill_to)))
        # Backend processingFrequency is interpreted in minutes (e.g. 1439 ~= daily).
        return last is None or time.time() - last >= frequency * 60

    async def run_once(
        self,
        only: set[str] | None = None,
        force: bool = False,
        only_clients: set[str] | None = None,
    ) -> dict:
        async with self._run_lock:
            run_id = uuid.uuid4().hex[:12]
            run_id_var.set(run_id)
            with run_file_logger(run_id=run_id, logs_dir=self.sv.settings.logs_dir) as log_file:
                self.last_log_file = log_file
                log_lifecycle("RUN STARTED", dry_run=bool(self.sv.settings.dry_run))
                result = await self._run_once(only, force, only_clients)
                return result

    async def _run_once(
        self,
        only: set[str] | None,
        force: bool,
        only_clients: set[str] | None,
    ) -> dict:
        started_mono = time.monotonic()
        self.last_results = []
        summary: dict[str, dict] = {}
        debug_dir = self.sv.settings.debug_dir
        run_totals = {
            "found": 0,
            "not_found": 0,
            "failed": 0,
            "not_attempted": 0,
            "tms_submitted": 0,
            "tms_failed": 0,
            "tms_skipped": 0,
        }

        def selected(config: CarrierConfig) -> bool:
            carrier = self.registry.create(config, debug_dir=debug_dir)
            if only:
                identifiers = {config.carrier_code.upper()}
                if carrier is not None:
                    identifiers.add(carrier.code.upper())
                if not identifiers.intersection(only):
                    return False

            customer_name = (config.customer_name or "").strip().upper()
            if (
                only_clients
                and (carrier is None or carrier.client_name.upper() not in only_clients)
                and str(config.bill_to).upper() not in only_clients
                and customer_name not in only_clients
            ):
                return False

            if carrier is None:
                summary[f"{config.bill_to}/{config.carrier_code}"] = {
                    "requested": 0,
                    "failures": 1,
                    "error": "unsupported carrier",
                }
                log_website(
                    carrier=config.carrier_code,
                    url=config.tracking_url or "",
                    status="FAILED",
                    reason=f"no carrier plugin registered for bill_to={config.bill_to}",
                )
                return False

            if not self._due(config, carrier, force):
                summary[f"{carrier.client_name}/{config.carrier_code}"] = {
                    "requested": 0,
                    "skipped_not_due": 1,
                }
                return False
            return True

        empty_groups: set[tuple[int, str]] = set()

        def intake_empty(config: CarrierConfig) -> None:
            empty_groups.add((int(config.bill_to), config.carrier_code))
            carrier = self.registry.create(config, debug_dir=debug_dir)
            if carrier is not None:
                self._last_run[
                    (carrier.client_name, config.carrier_code.upper(), int(config.bill_to))
                ] = time.time()

        grouped = await build_jobs(self.sv.backend, include_config=selected, on_empty=intake_empty)
        groups: dict[tuple[int, str], list] = {}
        for carriers_map in grouped.values():
            for carrier_code, jobs in carriers_map.items():
                for job in jobs:
                    groups.setdefault((job.carrier.bill_to, carrier_code), []).append(job)

        grouped_carriers = sum(len(carriers_map) for carriers_map in grouped.values())
        carriers_fetched = max(len(set(groups) | empty_groups), grouped_carriers)

        active_groups = 0
        configured_limit = max(1, int(getattr(self.sv.settings, "max_concurrent_carriers", 1)))
        any_headed = any(
            (carrier := self.registry.create(jobs[0].carrier, debug_dir=debug_dir)) is not None
            and not _effective_headless(carrier)
            for jobs in groups.values()
        )
        effective_limit = 1 if any_headed else configured_limit
        semaphore = asyncio.Semaphore(effective_limit)
        carrier_locks: dict[str, asyncio.Lock] = {}

        async def scrape_group(key: tuple[int, str], jobs: list) -> None:
            nonlocal active_groups
            bill_to, code = key
            config = jobs[0].carrier
            carrier = self.registry.create(config, debug_dir=debug_dir)
            if carrier is None:
                summary[f"{bill_to}/{code}"] = {
                    "requested": len(jobs),
                    "failures": len(jobs),
                    "error": "unsupported carrier",
                }
                log_website(
                    carrier=code,
                    url=config.tracking_url or "",
                    status="FAILED",
                    reason=f"no carrier plugin registered for bill_to={bill_to}",
                )
                return

            lock = carrier_locks.setdefault(carrier.code, asyncio.Lock())
            async with semaphore, lock:
                active_groups += 1
                for job in jobs:
                    if job.carrier.user_name:
                        register_secret(job.carrier.user_name)
                    if job.carrier.password:
                        register_secret(job.carrier.password.get_secret_value())
                client_var.set(carrier.client_name)
                carrier_var.set(carrier.code)
                provider = self.sv.provider_factory(
                    carrier.browser_config,
                    self.sv.settings.browser_state_dir,
                )
                carrier_started = time.monotonic()
                try:
                    outcome = await carrier.track_batch(provider, jobs)
                    activity_stats = await publish_batch(
                        self.sv.settings,
                        self.sv.backend,
                        carrier,
                        jobs,
                        run_id_var.get() or "",
                        outcome,
                    )
                    label_key = f"{carrier.client_name}/{config.carrier_code}"
                    found_n = sum(1 for value in outcome.outcomes.values() if value == "found")
                    not_found_n = sum(1 for value in outcome.outcomes.values() if value == "not_found")
                    missing_n = sum(1 for value in outcome.outcomes.values() if value == "missing")
                    err_n = sum(1 for value in outcome.outcomes.values() if value == "error")
                    setup_failed = any(err.get("stage") == "setup" for err in outcome.errors)
                    not_attempted_n = err_n if setup_failed else 0
                    failed_n = (0 if setup_failed else err_n) + missing_n
                    tms_posted_n = activity_stats.get("posted", 0)
                    tms_failed_n = activity_stats.get("failed", 0)
                    tms_skipped_n = activity_stats.get("skipped", 0)

                    run_totals["found"] += found_n
                    run_totals["not_found"] += not_found_n
                    run_totals["failed"] += failed_n
                    run_totals["not_attempted"] += not_attempted_n
                    run_totals["tms_submitted"] += tms_posted_n
                    run_totals["tms_failed"] += tms_failed_n
                    run_totals["tms_skipped"] += tms_skipped_n

                    summary[label_key] = {
                        "requested": len(outcome.requested),
                        "received": len(outcome.received),
                        "found": found_n,
                        "not_found": not_found_n,
                        "missing": len(outcome.missing),
                        "errors": len(outcome.errors),
                        "not_attempted": not_attempted_n,
                        "activity_posted": tms_posted_n,
                        "activity_skipped": tms_skipped_n,
                        "activity_failed": tms_failed_n,
                    }
                    self.last_results.append(
                        {
                            "client": carrier.client_name,
                            "carrier": carrier.code,
                            "bill_to": bill_to,
                            "result": outcome,
                        }
                    )
                    log_lifecycle(
                        "CARRIER COMPLETED",
                        carrier=carrier.code,
                        carrier_code=config.carrier_code,
                        client=carrier.client_name,
                        bill_to=bill_to,
                        requested=len(outcome.requested),
                        found=found_n,
                        not_found=not_found_n,
                        failed=failed_n,
                        not_attempted=not_attempted_n,
                        tms_posted=tms_posted_n,
                        tms_failed=tms_failed_n,
                        tms_skipped=tms_skipped_n,
                        duration_ms=round((time.monotonic() - carrier_started) * 1000, 1),
                    )
                    if outcome.error_type == "ChallengeError" or any(
                        err.get("type") == "ChallengeError" for err in outcome.errors
                    ):
                        blocked_refs = [
                            j.search_value
                            for j in jobs
                            if outcome.outcomes.get(j.search_value) == "error"
                        ]
                        await self.sv.queue.raise_(
                            run_id_var.get() or "",
                            carrier.client_name,
                            carrier.code,
                            str(bill_to),
                            blocked_refs or outcome.requested,
                            outcome.error_message
                            or "Carrier anti-bot challenge requires intervention",
                            carrier.tracking_url or config.tracking_url,
                        )
                    if not outcome.error_type:
                        self._last_run[
                            (carrier.client_name, config.carrier_code.upper(), int(bill_to))
                        ] = time.time()
                finally:
                    try:
                        await provider.close()
                    except Exception:
                        pass

        async def run_group_safe(key: tuple[int, str], jobs: list) -> None:
            bill_to, code = key
            try:
                await scrape_group(key, jobs)
            except Exception as exc:
                summary[f"{bill_to}/{code}"] = {"failures": 1, "error": type(exc).__name__}
                run_totals["failed"] += len(jobs)
                log_scrape(
                    carrier=code,
                    pro=",".join(j.search_value for j in jobs),
                    housebill=",".join(str(j.shipment.housebill or "") for j in jobs),
                    outcome="ERROR",
                    count=len(jobs),
                    failure_kind=classify_failure(exc),
                    reason=f"carrier batch failed ({type(exc).__name__}: {exc})",
                )

        if groups and effective_limit == 1:
            for key, jobs in groups.items():
                await run_group_safe(key, jobs)
        elif groups:
            await asyncio.gather(*(run_group_safe(key, jobs) for key, jobs in groups.items()))

        client_var.set("-")
        carrier_var.set("-")
        jobs_total = sum(len(j) for j in groups.values())
        log_lifecycle(
            "RUN SUMMARY",
            carriers_processed=active_groups,
            shipments_total=jobs_total,
            found=run_totals["found"],
            not_found=run_totals["not_found"],
            failed=run_totals["failed"],
            not_attempted=run_totals["not_attempted"],
            tms_submitted=run_totals["tms_submitted"],
            tms_failed=run_totals["tms_failed"],
            tms_skipped=run_totals["tms_skipped"],
            duration_ms=round((time.monotonic() - started_mono) * 1000, 1),
        )
        return {**summary, "scrape_results": self.last_results}
