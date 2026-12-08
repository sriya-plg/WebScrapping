"""Self-contained Saia LTL Freight scraper and TMS mapper."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.saia.config import SAIA_CONFIG, SaiaConfig
from app.carriers.saia.mapper import build_saia_activity, parse_saia_response
from app.carriers.shared.browser_actions import (
    check_not_found_markers,
    fill_gradual,
    fill_multiline_instant,
    resolve_tracking_controls,
    response_url_without_query,
    verify_tracking_input,
    wait_before_submit,
)
from app.carriers.shared.parsing import clean_pro, path_values_any, pro_digits
from app.carriers.shared.recaptcha import handle_recaptcha
from app.exceptions import ChallengeError
from app.observability.tracing import traced_step
from app.logging_setup import log
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

logger = logging.getLogger(__name__)

_SAIA_ITEM_PRO_PATH = "proNumber|referenceNumbers.proNumber"
_SAIA_SINGLE_OBJECT_KEYS = ("referenceNumbers", "shipment", "proNumber", "shipmentInformation", "history")
_DEFAULT_NOT_FOUND_MARKERS = (
    "not found or tracking information unavailable",
    "tracking information unavailable",
    "no shipments found",
)


class SaiaCarrier(BaseCarrier):
    """Saia scraper: gradual typing, reCAPTCHA assist, single-batch summary + full-details click."""

    definition: SaiaConfig = SAIA_CONFIG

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
        if isinstance(raw, dict):
            if any(key in raw for key in _SAIA_SINGLE_OBJECT_KEYS):
                return "found", {"data_count": 1}
        return super().classify_raw(raw)

    def _assign_batch_response(
        self,
        response: CapturedResponse,
        keys: dict[str, str],
        result: ScrapeBatchResult,
        *,
        mark_unmatched_not_found: bool,
    ) -> bool:
        raw = response.json
        if isinstance(raw, dict):
            if isinstance(raw.get("data"), list):
                raw = raw["data"]
            elif any(key in raw for key in _SAIA_SINGLE_OBJECT_KEYS):
                raw = [raw]
        if not isinstance(raw, list):
            return False

        matched: set[str] = set()
        for item in raw:
            for value in path_values_any(item, _SAIA_ITEM_PRO_PATH):
                normalized = self.normalize_pro(value)
                if normalized not in keys:
                    continue
                matched.add(normalized)
                self.record_pro_response(keys[normalized], item, result)

        if matched:
            if mark_unmatched_not_found:
                for normalized in set(keys) - matched:
                    pro = keys[normalized]
                    result.received[pro] = []
                    result.outcomes[pro] = "not_found"
                    result.summaries[pro] = {
                        "error_message": "shipment not found in carrier batch response",
                        "data_count": 0,
                    }
            return True

        if not raw:
            for pro in keys.values():
                self.record_pro_response(pro, raw, result)
            log(
                logger,
                logging.WARNING,
                "single batch API returned empty list",
                pros=list(keys.values()),
                chunk_size=len(keys),
            )
            return True

        log(
            logger,
            logging.WARNING,
            "single batch API had no PRO keys matching this chunk",
            item_count=len(raw),
            pros=list(keys.values())[:5],
        )
        return False

    async def _collect_full_details(
        self,
        session: BrowserSession,
        keys: dict[str, str],
        result: ScrapeBatchResult,
    ) -> None:
        cfg = self.definition
        if not cfg.detail_response_pattern:
            return
        detail_rx = re.compile(cfg.detail_response_pattern)

        for normalized, pro in keys.items():
            if result.outcomes.get(pro) != "found":
                continue
            # Skip clicking if we already captured a full-details payload containing history.
            existing = result.received.get(pro)
            if isinstance(existing, dict) and existing.get("history"):
                continue

            digits = normalized if normalized.isdigit() else pro_digits(normalized)
            pro_rx = r"\D*".join(digits)
            selector = cfg.detail_click_selector.replace(
                "{pro_rx}", pro_rx.replace("\\", "\\\\")
            ).replace("{pro}", digits)
            try:
                got = await session.capture_all(
                    lambda s=selector: session.click(s),
                    timeout_s=cfg.detail_timeout_s,
                    settle_s=cfg.detail_settle_s,
                    until=lambda rs: any(detail_rx.search(r.url) and r.status == 200 for r in rs),
                )
                details = [r for r in got if detail_rx.search(r.url) and r.status == 200 and r.json]
                if not details:
                    log(
                        logger,
                        logging.WARNING,
                        "no full-details response after click",
                        pro=pro,
                        selector=selector,
                    )
                else:
                    one = {normalized: pro}
                    for resp in details:
                        if self._assign_batch_response(
                            resp, one, result, mark_unmatched_not_found=False
                        ):
                            continue
                        # Never overwrite `pro` with a response that carries a different PRO number.
                        resp_pros = [self.normalize_pro(v) for v in path_values_any(resp.json, _SAIA_ITEM_PRO_PATH)]
                        if not resp_pros:
                            self.record_pro_response(pro, resp.json, result)
            except Exception as exc:
                log(
                    logger,
                    logging.WARNING,
                    "full-details capture failed",
                    pro=pro,
                    error=type(exc).__name__,
                    detail=str(exc)[:200],
                )

            try:
                if cfg.detail_back_selector and await session.is_visible(cfg.detail_back_selector):
                    await session.click(cfg.detail_back_selector)
                else:
                    await session.evaluate("() => history.back()")
            except Exception:
                pass
            if cfg.detail_back_settle_s > 0:
                await asyncio.sleep(cfg.detail_back_settle_s)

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
            gradual = cfg.typing_delay_ms > 0 or self.effective_inter_pro_delay_s > 0
            if gradual:
                expected_text = await fill_gradual(
                    session,
                    input_sel,
                    entered,
                    delimiter="\n",
                    typing_delay_ms=cfg.typing_delay_ms,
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
            await handle_recaptcha(
                session,
                carrier_code=self.code,
                headless_default=self.browser_config.headless,
                assist_wait_s=cfg.challenge_wait_s,
            )

        pattern = re.compile(cfg.response_url_pattern)
        detail_rx = re.compile(cfg.detail_response_pattern) if cfg.detail_response_pattern else None

        def is_detail(resp: CapturedResponse) -> bool:
            return bool(detail_rx and detail_rx.search(resp.url))

        async with traced_step(
            11,
            "wait for API response",
            extra={"pattern": cfg.response_url_pattern, "timeout_s": cfg.response_timeout_s},
        ) as step11:
            responses = await session.capture_all(
                lambda: session.click(submit_sel),
                timeout_s=cfg.response_timeout_s,
                settle_s=cfg.idle_window_s,
                until=lambda rs: any(pattern.search(r.url) for r in rs),
            )
            matches = [r for r in responses if pattern.search(r.url)]
            # Apply summary responses first, then full-details so richer payloads always win.
            matches = sorted(matches, key=lambda r: 1 if is_detail(r) else 0)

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
                if self._assign_batch_response(
                    response,
                    keys,
                    result,
                    mark_unmatched_not_found=not is_detail(response),
                ):
                    continue
                if len(keys) == 1:
                    only_pro = next(iter(keys.values()))
                    self.record_pro_response(only_pro, response.json, result)
            await self._collect_full_details(session, keys, result)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_saia_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_saia_activity(job, result, ctx)
