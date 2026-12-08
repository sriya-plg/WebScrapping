"""Self-contained Estes carrier scraper and TMS mapper."""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import parse_qs, urlsplit

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.estes.config import ESTES_CONFIG, EstesConfig
from app.carriers.estes.mapper import build_estes_activity, parse_estes_response
from app.carriers.shared.browser_actions import (
    check_not_found_markers,
    fill_gradual,
    fill_multiline_instant,
    resolve_tracking_controls,
    response_url_without_query,
    verify_tracking_input,
    wait_before_submit,
)
from app.carriers.shared.parsing import clean_pro, get_path, path_values
from app.exceptions import ChallengeError
from app.observability.tracing import traced_step
from app.logging_setup import log
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

logger = logging.getLogger(__name__)


class EstesCarrier(BaseCarrier):
    """Estes Express Lines scraper: multiline textarea, per-PRO XHR capture, 50010 not-found."""

    definition: EstesConfig = ESTES_CONFIG

    def format_pro(self, pro: str) -> str:
        return clean_pro(pro, strip_spaces_dashes=True, max_digits=self.definition.pro_input_digits)

    def normalize_pro(self, value: Any) -> str:
        return clean_pro(
            value,
            strip_spaces_dashes=True,
            max_digits=self.definition.pro_input_digits,
        ).casefold()

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        if isinstance(raw, list):
            return ("found" if raw else "not_found"), {"data_count": len(raw)}
        data_val = raw.get("data") if isinstance(raw, dict) and "data" in raw else get_path(raw, "data")
        err_msg = get_path(raw, "error.message")
        err_code = get_path(raw, "error.code")
        summary: dict[str, Any] = {"error_code": err_code, "error_message": err_msg}

        if isinstance(raw, dict) and not (err_msg or err_code is not None):
            if raw.get("shipment") is not None:
                summary["data_count"] = 1
                return "found", summary

        if isinstance(data_val, list):
            summary["data_count"] = len(data_val)
            if data_val:
                return "found", summary
            if err_msg or err_code is not None:
                not_found_codes = {str(code) for code in self.definition.not_found_codes}
                if not_found_codes and err_code is not None and str(err_code) not in not_found_codes:
                    return "captured", summary
                return "not_found", summary

        if err_msg or err_code is not None:
            return "not_found", summary
        return "captured", summary

    def _matched_pro_keys(self, response: CapturedResponse, keys: dict[str, str]) -> set[str]:
        found = {
            normalized
            for value in path_values(response.json, "data[].pro")
            if (normalized := self.normalize_pro(value)) in keys
        }
        if found:
            return found
        # Fallback for direct flat fixtures or query-param correlated responses (e.g. ?pro=1848508033).
        for alt_path in ("proNumber", "pro"):
            for value in path_values(response.json, alt_path):
                normalized = self.normalize_pro(value)
                if normalized in keys:
                    found.add(normalized)
        if found:
            return found
        query = parse_qs(urlsplit(response.url).query)
        for param in ("pro", "proNumber", "pronumber"):
            for raw_val in query.get(param, []):
                normalized = self.normalize_pro(raw_val)
                if normalized in keys:
                    found.add(normalized)
        return found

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
                [cfg.input_selector, *cfg.input_selector_fallbacks],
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
            if self.effective_inter_pro_delay_s > 0:
                expected_text = await fill_gradual(
                    session,
                    input_sel,
                    entered,
                    delimiter="\n",
                    typing_delay_ms=0.0,
                    inter_pro_delay_s=self.effective_inter_pro_delay_s,
                )
            else:
                expected_text = await fill_multiline_instant(session, input_sel, entered, delimiter="\n")
            await verify_tracking_input(session, input_sel, expected_text)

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
                lambda: session.click(submit_sel),
                timeout_s=cfg.response_timeout_s,
                settle_s=cfg.idle_window_s,
                until=lambda _rs: False,  # Collect all per-PRO responses until idle or timeout.
            )
            matches = [r for r in responses if pattern.search(r.url)]
            if not matches and responses:
                # Loose JSON fallback if Estes renames its tracking API host/path.
                for response in responses:
                    if (
                        self._matched_pro_keys(response, keys)
                        or (isinstance(response.json, dict) and response.json.get("data") is not None)
                        or isinstance(response.json, list)
                    ):
                        matches.append(response)

            if await session.looks_blocked(block_markers):
                raise ChallengeError("carrier challenge detected")

            if not matches:
                not_found = await check_not_found_markers(session, cfg.not_found_markers)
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
                for normalized in self._matched_pro_keys(response, keys):
                    self.record_pro_response(keys[normalized], response.json, result)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_estes_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_estes_activity(job, result, ctx)
