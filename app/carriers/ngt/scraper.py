"""Self-contained NGT (Cuda Cartage TMS) carrier scraper."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.ngt.config import NGT_CONFIG, NgtConfig
from app.carriers.ngt.mapper import build_ngt_activity, parse_ngt_response
from app.carriers.shared.browser_actions import (
    check_not_found_markers,
    resolve_tracking_controls,
    wait_before_submit,
)
from app.carriers.shared.parsing import clean_pro
from app.exceptions import ChallengeError
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.observability.tracing import traced_step
from app.tms.payload import ActivityContext, CarrierActivityPayload


def is_shipment_detail_graphql(raw: Any) -> bool:
    """Return True only for the post-click `query Shipment` GraphQL response (not list queries)."""
    if not isinstance(raw, dict):
        return False
    data = raw.get("data")
    if not isinstance(data, dict):
        return False
    return isinstance(data.get("shipment"), dict)


class NgtCarrier(BaseCarrier):
    """NGT (Cuda Cartage TMS) scraper: login -> search ref -> click detail link -> capture `query Shipment` GraphQL."""

    definition: NgtConfig = NGT_CONFIG

    def format_pro(self, pro: str) -> str:
        return clean_pro(pro, strip_spaces_dashes=True)

    def normalize_pro(self, value: Any) -> str:
        return clean_pro(value, strip_spaces_dashes=True).casefold()

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        if isinstance(raw, dict):
            if raw.get("notFound") is True:
                return "not_found", {"error_message": "shipment not found in NGT portal", "data_count": 0}
            data = raw.get("data")
            if isinstance(data, dict) and "shipment" in data:
                shipment = data.get("shipment")
                if isinstance(shipment, dict):
                    return "found", {"data_count": 1}
                return "not_found", {"error_message": "shipment null in GraphQL response", "data_count": 0}
        return super().classify_raw(raw)

    async def _ensure_on_tracking_board(self, session: BrowserSession, input_sel: str) -> None:
        if await session.is_visible(input_sel):
            return
        cfg = self.definition
        if cfg.back_selector and await session.is_visible(cfg.back_selector):
            await session.click(cfg.back_selector)
            await session.wait_for_selector(input_sel, timeout_s=10.0)
            return
        current = session.current_url() or ""
        if "/shipment/" in current:
            await session.evaluate("() => history.back()")
            await session.wait_for_selector(input_sel, timeout_s=10.0)

    async def _return_to_tracking_board(self, session: BrowserSession, input_sel: str) -> None:
        cfg = self.definition
        try:
            if cfg.back_selector and await session.is_visible(cfg.back_selector):
                await session.click(cfg.back_selector)
            elif "/shipment/" in (session.current_url() or ""):
                await session.evaluate("() => history.back()")
            await session.wait_for_selector(input_sel, timeout_s=10.0)
        except Exception:
            pass

    async def _wait_for_row_link(
        self,
        session: BrowserSession,
        entered_pro: str,
        timeout_s: float,
    ) -> str | None:
        cfg = self.definition
        row_selector = cfg.row_link_template.replace("{pro}", entered_pro)
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            if await session.is_visible(row_selector):
                return row_selector
            if await check_not_found_markers(session, cfg.not_found_markers):
                return None
            await asyncio.sleep(0.35)
        return row_selector if await session.is_visible(row_selector) else None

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

        job = chunk[0]
        entered_pro = self.format_pro(job.search_value)

        async with traced_step(
            8,
            "wait for input/submit controls",
            extra={"input_selector": cfg.input_selector, "timeout_s": 12},
        ) as step8:
            await self._ensure_on_tracking_board(session, cfg.input_selector)
            input_sel, _ = await resolve_tracking_controls(
                session,
                [cfg.input_selector, *cfg.input_selector_fallbacks],
                "",
            )
            step8.set_info(resolved_input=input_sel)

        async with traced_step(
            9,
            "enter PROs",
            extra={"pro_count": 1, "pros": [job.search_value], "entered_pros": [entered_pro]},
        ):
            # Let the debounced search GraphQL request settle before clicking the row link.
            await session.capture_all(
                lambda: session.fill(input_sel, entered_pro, human=False),
                timeout_s=min(8.0, cfg.response_timeout_s),
                settle_s=0.8,
            )
            row_link_sel = await self._wait_for_row_link(
                session,
                entered_pro,
                timeout_s=min(15.0, cfg.response_timeout_s),
            )

        if row_link_sel is None:
            await check_not_found_markers(session, cfg.not_found_markers)
            self.record_pro_response(job.search_value, {"notFound": True, "referenceNumber": job.search_value}, result)
            return

        async with traced_step(10, "click submit", extra={"submit_selector": row_link_sel}):
            await wait_before_submit(
                session,
                row_link_sel,
                response_timeout_s=cfg.response_timeout_s,
                pre_submit_delay_s=cfg.pre_submit_delay_s,
                action_min_delay_s=cfg.action_min_delay_s,
                action_max_delay_s=cfg.action_max_delay_s,
            )

        pattern = re.compile(cfg.response_url_pattern)

        def is_target_detail(resp: CapturedResponse) -> bool:
            return bool(pattern.search(resp.url) and is_shipment_detail_graphql(resp.json))

        async with traced_step(
            11,
            "wait for API response",
            extra={"pattern": cfg.response_url_pattern, "timeout_s": cfg.response_timeout_s},
        ) as step11:
            responses = await session.capture_all(
                lambda: session.click(row_link_sel),
                timeout_s=cfg.response_timeout_s,
                settle_s=cfg.idle_window_s,
                until=lambda rs: any(is_target_detail(r) for r in rs),
            )
            matches = [r for r in responses if is_target_detail(r)]

            if await session.looks_blocked(block_markers):
                raise ChallengeError("carrier challenge detected")

            if not matches:
                raise TimeoutError("no NGT Shipment detail GraphQL response captured")

            step11.set_info(matched_count=len(matches), total_responses=len(responses))

        async with traced_step(
            12,
            "parse response JSON per PRO",
            extra={"matches": len(matches), "pros": [job.search_value]},
        ):
            chosen = matches[-1]
            self.record_pro_response(job.search_value, chosen.json, result)
            self.record_api_response(chosen, job.search_value)

        await self._return_to_tracking_board(session, input_sel)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_ngt_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_ngt_activity(job, result, ctx)
