"""Self-contained Forward Air carrier scraper and TMS mapper."""
from __future__ import annotations

import logging
import re
from typing import Any

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.forward_air.config import FORWARD_AIR_CONFIG, ForwardAirConfig
from app.carriers.forward_air.mapper import build_forward_air_activity, parse_forward_air_response
from app.carriers.shared.browser_actions import (
    check_not_found_markers,
    fill_tag_input,
    resolve_tracking_controls,
    response_url_without_query,
    wait_before_submit,
)
from app.carriers.shared.parsing import clean_pro, path_values
from app.exceptions import ChallengeError
from app.observability.tracing import traced_step
from app.logging_setup import log
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

logger = logging.getLogger(__name__)

_DEFAULT_NOT_FOUND_MARKERS = (
    "not found or tracking information unavailable",
    "tracking information unavailable",
    "no shipments found",
)


class ForwardAirCarrier(BaseCarrier):
    """Forward Air scraper: tag-chip input (fill + Enter), force submit click, results[] batch."""

    definition: ForwardAirConfig = FORWARD_AIR_CONFIG

    def format_pro(self, pro: str) -> str:
        return clean_pro(pro, strip_spaces_dashes=True, strip_leading_zeros=False)

    def normalize_pro(self, value: Any) -> str:
        return clean_pro(value, strip_spaces_dashes=True, strip_leading_zeros=False).casefold()

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        if isinstance(raw, list):
            return ("found" if raw else "not_found"), {"data_count": len(raw)}
        if isinstance(raw, dict):
            if isinstance(raw.get("results"), list):
                items = raw["results"]
                return ("found" if items else "not_found"), {"data_count": len(items)}
            if raw.get("AirbillNumber") is not None:
                return "found", {"data_count": 1}
        return super().classify_raw(raw)

    def _assign_results_batch(
        self,
        response: CapturedResponse,
        keys: dict[str, str],
        result: ScrapeBatchResult,
    ) -> bool:
        raw = response.json
        if isinstance(raw, dict) and isinstance(raw.get("results"), list):
            items = raw["results"]
        elif isinstance(raw, list):
            items = raw
        else:
            return False

        matched: set[str] = set()
        for item in items:
            for value in path_values(item, "AirbillNumber"):
                normalized = self.normalize_pro(value)
                if normalized not in keys:
                    continue
                matched.add(normalized)
                self.record_pro_response(keys[normalized], item, result)

        if matched:
            return True
        if not items:
            for pro in keys.values():
                self.record_pro_response(pro, items, result)
            return True
        return False

    async def scrape_chunk(
        self,
        session: BrowserSession,
        chunk: list[TrackingJob],
        result: ScrapeBatchResult,
    ) -> None:
        cfg = self.definition
        block_markers = list(cfg.block_markers) or None
        if await session.looks_blocked(block_markers):
            raise ChallengeError("carrier challenge detected")

        async with traced_step(
            8,
            "wait for input/submit controls",
            extra={"input_selector": cfg.input_selector, "submit_selector": cfg.submit_selector, "timeout_s": 12},
        ) as step8:
            input_sel, submit_sel = await resolve_tracking_controls(
                session,
                [cfg.input_selector],
                cfg.submit_selector,
            )
            step8.set_info(resolved_input=input_sel, resolved_submit=submit_sel)

        keys = {self.normalize_pro(job.search_value): job.search_value for job in chunk}
        entered = [self.format_pro(job.search_value) for job in chunk]

        async with traced_step(
            9,
            "enter PROs",
            extra={"pro_count": len(chunk), "pros": [j.search_value for j in chunk], "entered_pros": entered},
        ):
            # Forward Air converts each PRO + Enter into a tag chip, clearing the raw input value.
            await fill_tag_input(
                session,
                input_sel,
                entered,
                inter_pro_delay_s=self.effective_inter_pro_delay_s,
            )

        async with traced_step(10, "click submit", extra={"submit_selector": submit_sel}):
            await wait_before_submit(
                session,
                submit_sel,
                response_timeout_s=cfg.response_timeout_s,
                pre_submit_delay_s=cfg.pre_submit_delay_s,
                action_min_delay_s=cfg.action_min_delay_s,
                action_max_delay_s=cfg.action_max_delay_s,
            )

        pattern = re.compile(cfg.response_url_pattern)

        async with traced_step(
            11,
            "wait for API response",
            extra={"pattern": cfg.response_url_pattern, "timeout_s": cfg.response_timeout_s},
        ) as step11:
            responses = await session.capture_all(
                lambda: session.click(submit_sel, force=True),
                timeout_s=cfg.response_timeout_s,
                settle_s=cfg.idle_window_s,
                until=lambda rs: any(pattern.search(r.url) for r in rs),
            )
            matches = [r for r in responses if pattern.search(r.url)]
            if await session.looks_blocked(block_markers):
                raise ChallengeError("carrier challenge detected")

            if not matches:
                not_found = await check_not_found_markers(session, _DEFAULT_NOT_FOUND_MARKERS)
                if not_found:
                    log(
                        logger,
                        logging.WARNING,
                        "carrier site reports tracking not found",
                        pros=list(keys.values()),
                        detail=not_found[:200],
                    )
                else:
                    log(
                        logger,
                        logging.WARNING,
                        "no tracking JSON matched pattern",
                        pattern=cfg.response_url_pattern,
                        captured_json_urls=[response_url_without_query(r.url) for r in responses[:12]],
                        captured_count=len(responses),
                    )
                    raise TimeoutError("no tracking JSON response matched the configured URL pattern")
            step11.set_info(matched_count=len(matches), total_responses=len(responses))

        async with traced_step(
            12,
            "parse response JSON per PRO",
            extra={"matches": len(matches), "pros": list(keys.values())},
        ):
            for response in matches:
                if self._assign_results_batch(response, keys, result):
                    continue
                if len(keys) == 1:
                    only_pro = next(iter(keys.values()))
                    self.record_pro_response(only_pro, response.json, result)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_forward_air_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_forward_air_activity(job, result, ctx)
