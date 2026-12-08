"""Self-contained FedEx carrier scraper and TMS mapper."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.fedex.config import FEDEX_CONFIG, FedExConfig
from app.carriers.fedex.mapper import build_fedex_activity, parse_fedex_response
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


_OVERLAY_CLOSE_SELECTORS = (
    "dialog.fxg-u-modal a.js-modal-close",
    "#fedexmodal button.close",
    "#desktopModal button.close",
    ".callout .closebtn",
    'button:has-text("Accept All Cookies")',
    'button:has-text("ACCEPT ALL COOKIES")',
)

_SUPPRESS_PROMO_MODALS_JS = """() => {
  document.querySelectorAll('dialog.fxg-u-modal[open]').forEach((d) => {
    try { d.close(); } catch (_) {}
  });
  if (!document.getElementById('__fedex_suppress_promos')) {
    const style = document.createElement('style');
    style.id = '__fedex_suppress_promos';
    style.textContent = 'dialog.fxg-u-modal, #fedexmodal, #desktopModal, .callout, .modal-backdrop { display: none !important; pointer-events: none !important; }';
    (document.head || document.documentElement).appendChild(style);
  }
}"""


async def _dismiss_overlays(session: BrowserSession) -> bool:
    """Close/suppress FedEx cookie banners and delayed promotional/location popups."""
    dismissed = False
    for sel in _OVERLAY_CLOSE_SELECTORS:
        try:
            if await session.is_visible(sel):
                await session.click(sel)
                dismissed = True
                log(logger, logging.INFO, "fedex overlay dismissed", selector=sel)
        except Exception:
            continue
    if getattr(session, "page", None) is not None:
        try:
            await session.evaluate(_SUPPRESS_PROMO_MODALS_JS)
        except Exception:
            pass
    return dismissed


async def _resolve_submit_selector(
    session: BrowserSession,
    candidates: tuple[str, ...],
    fallback: str,
) -> str:
    for selector in candidates:
        if selector and await session.wait_for_selector(selector, timeout_s=8):
            return selector
    return fallback


class FedExCarrier(BaseCarrier):
    """FedEx scraper: homepage tracking input -> `/fedextrack/` -> `api.fedex.com/track/v2/shipments`."""

    definition: FedExConfig = FEDEX_CONFIG

    def format_pro(self, pro: str) -> str:
        return clean_pro(pro, strip_spaces_dashes=True).upper()

    def normalize_pro(self, value: Any) -> str:
        return clean_pro(value, strip_spaces_dashes=True).casefold()

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        if not isinstance(raw, dict):
            return super().classify_raw(raw)

        pkg: dict[str, Any] | None = None
        output = raw.get("output")
        if isinstance(output, dict):
            packages = output.get("packages")
            if isinstance(packages, list):
                if not packages:
                    return "not_found", {"error_message": "no packages returned", "data_count": 0}
                if isinstance(packages[0], dict):
                    pkg = packages[0]
        elif any(key in raw for key in ("trackingNbr", "scanEventList", "notFound", "invalid", "keyStatus")):
            pkg = raw

        errors = raw.get("errors")
        if isinstance(errors, list) and errors and pkg is None:
            first_err = errors[0] if isinstance(errors[0], dict) else {"message": str(errors[0])}
            err_code = first_err.get("code")
            err_msg = first_err.get("message") or "FedEx tracking API returned an error"
            return "not_found", {"error_code": err_code, "error_message": err_msg, "data_count": 0}

        if pkg is not None:
            pkg_err = pkg.get("error")
            if isinstance(pkg_err, dict) and (pkg_err.get("code") or pkg_err.get("message")):
                return "not_found", {
                    "error_code": pkg_err.get("code") or pkg.get("trackErrCD"),
                    "error_message": pkg_err.get("message") or "tracking number not found",
                    "data_count": 0,
                }
            if pkg.get("notFound") is True or pkg.get("invalid") is True:
                return "not_found", {
                    "error_code": pkg.get("trackErrCD"),
                    "error_message": pkg.get("exceptionReason") or "tracking number not found",
                    "data_count": 0,
                }
            if pkg.get("successful") is False and not (pkg.get("keyStatus") or pkg.get("scanEventList")):
                return "not_found", {
                    "error_code": pkg.get("trackErrCD"),
                    "error_message": "tracking lookup unsuccessful",
                    "data_count": 0,
                }
            if any(
                pkg.get(k) not in (None, "", [])
                for k in ("keyStatus", "scanEventList", "trackingNbr", "successful")
            ):
                return "found", {"data_count": 1}

        return super().classify_raw(raw)

    def _assign_shipments_response(
        self,
        response: CapturedResponse,
        keys: dict[str, str],
        result: ScrapeBatchResult,
    ) -> bool:
        raw = response.json
        if not isinstance(raw, dict):
            return False

        output = raw.get("output")
        packages = output.get("packages") if isinstance(output, dict) else None
        if not isinstance(packages, list):
            if len(keys) == 1 and isinstance(raw.get("errors"), list):
                only_pro = next(iter(keys.values()))
                self.record_pro_response(only_pro, raw, result)
                return True
            return False

        matched = False
        for pkg in packages:
            if not isinstance(pkg, dict):
                continue
            for candidate in (pkg.get("trackingNbr"), pkg.get("displayTrackingNbr")):
                normalized = self.normalize_pro(candidate)
                if normalized in keys:
                    self.record_pro_response(keys[normalized], pkg, result)
                    matched = True
                    break

        if matched:
            return True
        if len(keys) == 1:
            only_pro = next(iter(keys.values()))
            self.record_pro_response(only_pro, raw, result)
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

        if await _dismiss_overlays(session) and cfg.landing_settle_s > 0:
            # Accepting cookies can trigger an async homepage A/B hero swap; let DOM settle.
            await asyncio.sleep(1.5)

        async with traced_step(
            8,
            "wait for input/submit controls",
            extra={"input_selector": cfg.input_selector, "submit_selector": cfg.submit_selector, "timeout_s": 12},
        ) as step8:
            input_sel, _ = await resolve_tracking_controls(
                session,
                [cfg.input_selector, *cfg.input_selector_fallbacks],
                cfg.submit_selector,
            )
            submit_sel = await _resolve_submit_selector(
                session,
                (cfg.submit_selector, *cfg.submit_selector_fallbacks),
                cfg.submit_selector,
            )
            step8.set_info(resolved_input=input_sel, resolved_submit=submit_sel)

        keys = {self.normalize_pro(job.search_value): job.search_value for job in chunk}
        entered = [self.format_pro(job.search_value) for job in chunk]
        entered_text = entered[0]

        async with traced_step(
            9,
            "enter PROs",
            extra={"pro_count": len(chunk), "pros": [j.search_value for j in chunk], "entered_pros": entered},
        ):
            await _dismiss_overlays(session)
            await session.fill(input_sel, entered_text, human=False)
            await verify_tracking_input(session, input_sel, entered_text)

        async with traced_step(10, "click submit", extra={"submit_selector": submit_sel}):
            await wait_before_submit(
                session,
                submit_sel,
                response_timeout_s=cfg.response_timeout_s,
                pre_submit_delay_s=cfg.pre_submit_delay_s,
                action_min_delay_s=cfg.action_min_delay_s,
                action_max_delay_s=cfg.action_max_delay_s,
            )
            await _dismiss_overlays(session)
            if getattr(session, "page", None) is not None:
                try:
                    current_val = await session.page.locator(input_sel).first.input_value(timeout=1500)
                except Exception:
                    current_val = ""
                if not current_val or entered_text not in current_val:
                    await session.fill(input_sel, entered_text, human=False)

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
                until=lambda rs: any(pattern.search(r.url) for r in rs),
            )
            matches = [r for r in responses if pattern.search(r.url)]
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
                    for pro in keys.values():
                        self.record_pro_response(pro, {"notFound": True}, result)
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
                self._assign_shipments_response(response, keys, result)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_fedex_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_fedex_activity(job, result, ctx)
