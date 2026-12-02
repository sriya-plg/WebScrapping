"""Self-contained National Delivery Systems carrier scraper and TMS mapper."""
from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.national.config import NATIONAL_CONFIG, NationalConfig
from app.carriers.national.mapper import (
    build_national_activity,
    parse_national_response,
)
from app.carriers.shared.browser_actions import (
    check_not_found_markers,
    resolve_tracking_controls,
    response_url_without_query,
    verify_tracking_input,
    wait_before_submit,
)
from app.carriers.shared.parsing import clean_pro
from app.core.diagnostics import traced_step
from app.core.exceptions import ChallengeError
from app.logging_setup import log
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

logger = logging.getLogger(__name__)


async def _resolve_submit_selector(
    session: BrowserSession,
    candidates: tuple[str, ...],
    fallback: str,
) -> str:
    for selector in candidates:
        if selector and await session.wait_for_selector(selector, timeout_s=8):
            return selector
    return fallback


async def _click_and_switch_to_page(
    session: BrowserSession,
    click_fn: Callable[[], Awaitable[Any]],
    url_pattern: re.Pattern[str],
    timeout_s: float,
) -> Any | None:
    """Run `click_fn`, then wait for a target=_blank popup (or same-tab navigation) matching `url_pattern`."""
    context = getattr(session, "context", None)
    orig_page = getattr(session, "page", None)
    if context is None or orig_page is None:
        await click_fn()
        return None

    before_pages = list(context.pages)
    new_pages: list[Any] = []

    def _on_page(new_page: Any) -> None:
        if new_page not in before_pages and new_page not in new_pages:
            new_pages.append(new_page)

    context.on("page", _on_page)
    try:
        await click_fn()
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            candidates = list(new_pages) + [
                p for p in context.pages if p not in before_pages and p not in new_pages
            ]
            for candidate in candidates:
                cur_url = getattr(candidate, "url", "") or ""
                if url_pattern.search(cur_url):
                    try:
                        await candidate.wait_for_load_state(
                            "domcontentloaded", timeout=int(timeout_s * 1000)
                        )
                    except Exception:
                        pass
                    return candidate
                try:
                    await candidate.wait_for_load_state("domcontentloaded", timeout=1500)
                except Exception:
                    pass
                cur_url = getattr(candidate, "url", "") or ""
                if url_pattern.search(cur_url):
                    return candidate

            if url_pattern.search(getattr(orig_page, "url", "") or ""):
                try:
                    await orig_page.wait_for_load_state("domcontentloaded", timeout=5000)
                except Exception:
                    pass
                return orig_page
            await asyncio.sleep(0.2)
    finally:
        try:
            context.remove_listener("page", _on_page)
        except Exception:
            pass

    raise TimeoutError(f"timed out waiting for navigation matching {url_pattern.pattern}")


def _is_terminal_capture(
    responses: list[CapturedResponse],
    detail_rx: re.Pattern[str],
    trace_rx: re.Pattern[str],
) -> bool:
    for resp in responses:
        if detail_rx.search(resp.url):
            return True
        if trace_rx.search(resp.url) and isinstance(resp.json, dict):
            if (
                resp.json.get("NO_RESULTS")
                or resp.json.get("MULTIPLE_RESULTS")
                or resp.json.get("REQUIRE_DISAMBIGUATION")
            ):
                return True
    return False


class NationalCarrier(BaseCarrier):
    """National Delivery Systems scraper: 2-step form submit -> TM4Web BillDetails XHR capture."""

    definition: NationalConfig = NATIONAL_CONFIG

    def format_pro(self, pro: str) -> str:
        # National's Track_Order form requires uppercase alphanumeric characters.
        return clean_pro(pro, strip_spaces_dashes=False).upper()

    def normalize_pro(self, value: Any) -> str:
        return clean_pro(value, strip_spaces_dashes=True).casefold()

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        if isinstance(raw, dict):
            if raw.get("NO_RESULTS"):
                return "not_found", {"error_message": "No Results found", "data_count": 0}
            if any(key in raw for key in ("TLORDER", "ODRSTAT", "TRACE")):
                tlorder = raw.get("TLORDER") if isinstance(raw.get("TLORDER"), dict) else {}
                odrstat = raw.get("ODRSTAT") if isinstance(raw.get("ODRSTAT"), list) else []
                has_data = bool(tlorder or odrstat)
                return ("found" if has_data else "not_found"), {"data_count": 1 if has_data else 0}
        return super().classify_raw(raw)

    def _matches_bill_details(self, raw: Any, target_key: str) -> bool:
        if not isinstance(raw, dict):
            return False
        if not any(key in raw for key in ("TLORDER", "ODRSTAT", "TRACE")):
            return False
        trace_rows = raw.get("TRACE")
        if isinstance(trace_rows, list):
            for row in trace_rows:
                if isinstance(row, dict) and self.normalize_pro(row.get("TRACE_NUMBER")) == target_key:
                    return True
        tlorder = raw.get("TLORDER")
        if isinstance(tlorder, dict) and self.normalize_pro(tlorder.get("BILL_NUMBER")) == target_key:
            return True
        # Single-item lookup: if BillDetails arrived without TRACE/BILL_NUMBER matching, accept it.
        return True

    async def _maybe_select_multiple_result(
        self,
        session: BrowserSession,
        trace_resp: CapturedResponse,
        detail_rx: re.Pattern[str],
        viewer_rx: re.Pattern[str],
        cfg: NationalConfig,
    ) -> list[CapturedResponse]:
        if not (isinstance(trace_resp.json, dict) and trace_resp.json.get("MULTIPLE_RESULTS")):
            return []
        context = getattr(session, "context", None)
        if context is not None:
            for page in reversed(list(context.pages)):
                if viewer_rx.search(getattr(page, "url", "") or ""):
                    session.page = page
                    break
        link_sel = 'a[href*="displayExternalBill"]'
        if not await session.wait_for_selector(link_sel, timeout_s=min(10.0, cfg.response_timeout_s)):
            return []
        followups = await session.capture_all(
            lambda: session.click(link_sel),
            timeout_s=cfg.response_timeout_s,
            settle_s=cfg.idle_window_s,
            until=lambda rs: any(detail_rx.search(r.url) for r in rs),
        )
        return [r for r in followups if detail_rx.search(r.url)]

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
        target_key = self.normalize_pro(job.search_value)
        entered = self.format_pro(job.search_value)
        already_on_external = bool(re.search(cfg.external_trace_page_pattern, session.current_url() or ""))

        orig_page = getattr(session, "page", None)
        context = getattr(session, "context", None)
        initial_pages = list(context.pages) if context is not None else []

        try:
            async with traced_step(
                8,
                "wait for input/submit controls",
                extra={"input_selector": cfg.input_selector, "submit_selector": cfg.submit_selector, "timeout_s": 12},
            ) as step8:
                primary_submit = cfg.second_submit_selector if already_on_external else cfg.submit_selector
                submit_fallbacks = (
                    cfg.second_submit_selector_fallbacks if already_on_external else cfg.submit_selector_fallbacks
                )
                input_sel, _ = await resolve_tracking_controls(
                    session,
                    [cfg.input_selector, *cfg.input_selector_fallbacks],
                    primary_submit,
                )
                submit_sel = await _resolve_submit_selector(
                    session,
                    (primary_submit, *submit_fallbacks),
                    primary_submit,
                )
                step8.set_info(resolved_input=input_sel, resolved_submit=submit_sel)

            async with traced_step(
                9,
                "enter PROs",
                extra={"pro_count": 1, "pros": [job.search_value], "entered_pros": [entered]},
            ):
                await session.fill(input_sel, entered, human=False)
                await verify_tracking_input(session, input_sel, entered)

            if not already_on_external:
                async with traced_step(10, "click submit", extra={"submit_selector": submit_sel}):
                    await wait_before_submit(
                        session,
                        submit_sel,
                        response_timeout_s=cfg.response_timeout_s,
                        pre_submit_delay_s=cfg.pre_submit_delay_s,
                        action_min_delay_s=cfg.action_min_delay_s,
                        action_max_delay_s=cfg.action_max_delay_s,
                    )
                    ext_rx = re.compile(cfg.external_trace_page_pattern)
                    ext_page = await _click_and_switch_to_page(
                        session,
                        lambda: session.click(submit_sel),
                        ext_rx,
                        cfg.response_timeout_s,
                    )
                    if ext_page is not None:
                        session.page = ext_page

                second_input_sel, _ = await resolve_tracking_controls(
                    session,
                    [cfg.second_input_selector, cfg.input_selector, *cfg.input_selector_fallbacks],
                    cfg.second_submit_selector,
                )
                second_submit_sel = await _resolve_submit_selector(
                    session,
                    (cfg.second_submit_selector, *cfg.second_submit_selector_fallbacks),
                    cfg.second_submit_selector,
                )
                current_ext_val = (await session.get_value(second_input_sel)).strip().upper()
                if current_ext_val != entered:
                    await session.fill(second_input_sel, entered, human=False)
                    await verify_tracking_input(session, second_input_sel, entered)
                await wait_before_submit(
                    session,
                    second_submit_sel,
                    response_timeout_s=cfg.response_timeout_s,
                    pre_submit_delay_s=cfg.pre_submit_delay_s,
                    action_min_delay_s=cfg.action_min_delay_s,
                    action_max_delay_s=cfg.action_max_delay_s,
                )
                final_submit_sel = second_submit_sel
            else:
                async with traced_step(10, "click submit", extra={"submit_selector": submit_sel}):
                    await wait_before_submit(
                        session,
                        submit_sel,
                        response_timeout_s=cfg.response_timeout_s,
                        pre_submit_delay_s=cfg.pre_submit_delay_s,
                        action_min_delay_s=cfg.action_min_delay_s,
                        action_max_delay_s=cfg.action_max_delay_s,
                    )
                final_submit_sel = submit_sel

            detail_rx = re.compile(cfg.response_url_pattern)
            trace_rx = re.compile(cfg.external_trace_url_pattern)
            viewer_rx = re.compile(cfg.bill_viewer_page_pattern)

            async with traced_step(
                11,
                "wait for API response",
                extra={"pattern": cfg.response_url_pattern, "timeout_s": cfg.response_timeout_s},
            ) as step11:
                responses = await session.capture_all(
                    lambda: session.click(final_submit_sel),
                    timeout_s=cfg.response_timeout_s,
                    settle_s=cfg.idle_window_s,
                    until=lambda rs: _is_terminal_capture(rs, detail_rx, trace_rx),
                )
                matches = [r for r in responses if detail_rx.search(r.url)]
                trace_matches = [r for r in responses if trace_rx.search(r.url)]

                if not matches and trace_matches:
                    for trace_resp in trace_matches:
                        extra_matches = await self._maybe_select_multiple_result(
                            session, trace_resp, detail_rx, viewer_rx, cfg
                        )
                        if extra_matches:
                            matches.extend(extra_matches)
                            break

                if await session.looks_blocked(block_markers):
                    raise ChallengeError("carrier challenge detected")

                not_found_payload: dict[str, Any] | None = None
                if not matches:
                    for trace_resp in trace_matches:
                        if isinstance(trace_resp.json, dict) and trace_resp.json.get("NO_RESULTS"):
                            not_found_payload = trace_resp.json
                            break

                    if not_found_payload is None:
                        if context is not None:
                            for page in reversed(list(context.pages)):
                                if viewer_rx.search(getattr(page, "url", "") or ""):
                                    session.page = page
                                    break
                        marker = await check_not_found_markers(session, cfg.not_found_markers)
                        if marker:
                            not_found_payload = {"NO_RESULTS": True}

                    if not_found_payload is not None:
                        log(
                            logger,
                            logging.WARNING,
                            "carrier site reports tracking not found",
                            pros=[job.search_value],
                            detail="No Results found",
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
                extra={"matches": len(matches), "pros": [job.search_value]},
            ):
                if matches:
                    for response in matches:
                        if self._matches_bill_details(response.json, target_key):
                            self.record_pro_response(job.search_value, response.json, result)
                            break
                elif not_found_payload is not None:
                    self.record_pro_response(job.search_value, not_found_payload, result)
        finally:
            if orig_page is not None:
                session.page = orig_page
            if context is not None:
                for page in list(context.pages):
                    if page not in initial_pages:
                        try:
                            await page.close()
                        except Exception:
                            pass

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_national_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_national_activity(job, result, ctx)
