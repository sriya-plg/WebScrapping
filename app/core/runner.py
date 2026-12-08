"""Carrier-agnostic orchestration: backend intake -> carrier scrape -> Pydantic TMS publish."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid

from app.carriers.base import BaseCarrier
from app.carriers.registry import CarrierRegistry, carrier_registry
from app.core.diagnostics import log_environment_report, setup_asyncio_exception_handler
from app.core.intake import build_jobs
from app.core.publisher import publish_batch
from app.logging_setup import (
    carrier_var,
    client_var,
    log,
    register_secret,
    run_file_logger,
    run_id_var,
)
from app.models import CarrierConfig

logger = logging.getLogger(__name__)


def _effective_headless(carrier: BaseCarrier) -> bool:
    env_headless = os.environ.get("BROWSER_HEADLESS") or os.environ.get("HEADLESS")
    if env_headless is not None:
        return env_headless.lower() in ("true", "1", "yes")
    if os.name == "posix" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return True
    return carrier.browser_config.headless


def _scraper_debug_enabled() -> bool:
    return os.environ.get("SCRAPER_DEBUG", "0").strip().lower() in ("1", "true", "yes")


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
        key = (carrier.client_name, carrier.code, int(config.bill_to))
        last = self._last_run.get(key)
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
                logger.info("run started | run_id=%s log_file=%s", run_id, log_file)
                try:
                    setup_asyncio_exception_handler(asyncio.get_running_loop(), logger)
                    scraper_debug = _scraper_debug_enabled()
                    if scraper_debug or logger.isEnabledFor(logging.DEBUG):
                        report_level = logging.INFO if scraper_debug else logging.DEBUG
                        log_environment_report(
                            self.sv.settings,
                            self.registry,
                            logger,
                            level=report_level,
                        )
                except Exception as exc:
                    logger.debug("optional diagnostics setup skipped: %s", type(exc).__name__)
                result = await self._run_once(only, force, only_clients)
                logger.info("run finished | run_id=%s log_file=%s", run_id, log_file)
                return result

    async def _run_once(
        self,
        only: set[str] | None,
        force: bool,
        only_clients: set[str] | None,
    ) -> dict:
        started = time.time()
        self.last_results = []
        summary: dict[str, dict] = {}
        debug_dir = self.sv.settings.debug_dir

        def selected(config: CarrierConfig) -> bool:
            carrier = self.registry.create(config, debug_dir=debug_dir)
            if only:
                identifiers = {config.carrier_code.upper()}
                if carrier is not None:
                    identifiers.add(carrier.code.upper())
                    identifiers.update(alias.upper() for alias in carrier.aliases)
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
                logger.error(
                    "no carrier plugin registered | bill_to=%s carrier_code=%s",
                    config.bill_to,
                    config.carrier_code,
                )
                return False

            if not self._due(config, carrier, force):
                summary[f"{carrier.client_name}/{carrier.code}"] = {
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
                self._last_run[(carrier.client_name, carrier.code, int(config.bill_to))] = time.time()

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
                logger.error(
                    "no carrier plugin registered | bill_to=%s carrier_code=%s",
                    bill_to,
                    code,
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
                    label_key = f"{carrier.client_name}/{carrier.code}"
                    found_n = sum(1 for value in outcome.outcomes.values() if value == "found")
                    not_found_n = sum(1 for value in outcome.outcomes.values() if value == "not_found")
                    summary[label_key] = {
                        "requested": len(outcome.requested),
                        "received": len(outcome.received),
                        "found": found_n,
                        "not_found": not_found_n,
                        "missing": len(outcome.missing),
                        "errors": len(outcome.errors),
                        "activity_posted": activity_stats.get("posted", 0),
                        "activity_skipped": activity_stats.get("skipped", 0),
                        "activity_failed": activity_stats.get("failed", 0),
                    }
                    self.last_results.append(
                        {
                            "client": carrier.client_name,
                            "carrier": carrier.code,
                            "bill_to": bill_to,
                            "result": outcome,
                        }
                    )
                    log(
                        logger,
                        logging.INFO,
                        "carrier batch complete",
                        client=carrier.client_name,
                        carrier_code=carrier.code,
                        bill_to=bill_to,
                        requested=len(outcome.requested),
                        received=len(outcome.received),
                        found=found_n,
                        not_found=not_found_n,
                        missing=len(outcome.missing),
                        failures=len(outcome.errors),
                        activity_posted=activity_stats.get("posted", 0),
                        activity_failed=activity_stats.get("failed", 0),
                        first_error=outcome.first_error or "",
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
                        self._last_run[(carrier.client_name, carrier.code, int(bill_to))] = time.time()
                finally:
                    try:
                        await provider.close()
                    except Exception as exc:
                        logger.warning(
                            "browser provider close failed | carrier=%s error=%s",
                            code,
                            type(exc).__name__,
                        )

        async def run_group_safe(key: tuple[int, str], jobs: list) -> None:
            bill_to, code = key
            try:
                await scrape_group(key, jobs)
            except Exception as exc:
                summary[f"{bill_to}/{code}"] = {"failures": 1, "error": type(exc).__name__}
                logger.exception(
                    "carrier batch failed | bill_to=%s carrier_code=%s",
                    bill_to,
                    code,
                )

        if not groups:
            log(
                logger,
                logging.INFO,
                "no pending shipments to scrape",
                run_id=run_id_var.get(),
                carriers_fetched=carriers_fetched,
            )
        elif effective_limit == 1:
            for key, jobs in groups.items():
                await run_group_safe(key, jobs)
        else:
            await asyncio.gather(*(run_group_safe(key, jobs) for key, jobs in groups.items()))

        jobs_built = sum(len(j) for j in groups.values())
        log(
            logger,
            logging.INFO,
            "run complete",
            run_id=run_id_var.get(),
            seconds=round(time.time() - started, 1),
            carriers_fetched=carriers_fetched,
            carriers_processed=active_groups,
            jobs_built=jobs_built,
            summary=summary,
        )
        return {**summary, "scrape_results": self.last_results}
