"""Self-contained Hubbard Express Air Freight (HUBB) carrier plugin.

Integrates with the e-Courier portal (``hubbardexpress.e-courier.com`` /
``portal.e-courier.com``):
  - Supports guest tracking via ``ecJsonCustomerPortal.asmx/GuestSearchOrders``
    (requires Order Number + Destination ZIP Code per portal validation).
  - Supports authenticated tracking via ``Login`` + ``SearchOrders`` when
    credentials are provided via backend ``CarrierConfig`` or environment vars.
  - Detects Cloudflare Turnstile and Google reCAPTCHA challenges cleanly and
    escalates ``HubbardChallengeError`` (``ChallengeError``) to the runner's
    intervention queue rather than fabricating data or bypassing challenges.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.browser.base import BrowserSession
from app.carriers.base import BaseCarrier
from app.carriers.hubbard_express.auth import (
    resolve_credentials,
    resolve_destination_zip,
    resolve_session_tokens,
    validate_order_number,
    validate_zip_code,
)
from app.carriers.hubbard_express.client import (
    build_authenticated_search_payload,
    build_guest_search_payload,
    is_auth_error_payload,
    is_cloudflare_challenge,
)
from app.carriers.hubbard_express.config import (
    GET_JSON_ORDER_PATH,
    GUEST_SEARCH_ORDERS_PATH,
    HUBBARD_EXPRESS_CONFIG,
    SEARCH_ORDERS_PATH,
    HubbardExpressConfig,
)
from app.carriers.hubbard_express.exceptions import (
    HubbardAuthError,
    HubbardChallengeError,
)
from app.carriers.hubbard_express.mapper import (
    build_hubbard_activity,
    parse_hubbard_response,
)
from app.carriers.shared.browser_actions import human_delay
from app.core.diagnostics import traced_step
from app.logging_setup import log
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

logger = logging.getLogger(__name__)


class HubbardExpressCarrier(BaseCarrier):
    """Hubbard Express Air Freight (HUBB, ID 577) carrier plugin."""

    definition: HubbardExpressConfig = HUBBARD_EXPRESS_CONFIG

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        """Classify an e-Courier JSON payload as ``found``, ``not_found``, or ``captured``."""
        if isinstance(raw, list):
            return ("found" if raw else "not_found"), {"data_count": len(raw)}
        if not isinstance(raw, dict):
            return "captured", {}

        status = str(raw.get("Status") or "").strip()
        desc = str(raw.get("StatusDescription") or raw.get("Message") or "").strip()
        summary: dict[str, Any] = {
            "error_code": status or None,
            "error_message": desc or None,
        }

        # Combined bundle {"search": ..., "detail": ...}
        if "detail" in raw or "search" in raw:
            detail = raw.get("detail")
            if isinstance(detail, dict) and isinstance(detail.get("Order"), dict):
                summary["data_count"] = 1
                return "found", summary
            if raw.get("search") is not None:
                return self.classify_raw(raw["search"])

        # GetJsonOrder: {"Order": {"@OrderID": ...}}
        if isinstance(raw.get("Order"), dict) and raw["Order"]:
            summary["data_count"] = 1
            return "found", summary

        # SearchOrders: {"Total": "3", "Orders": [...]}
        orders = raw.get("Orders")
        if isinstance(orders, list):
            summary["data_count"] = len(orders)
            return ("found" if orders else "not_found"), summary

        # GuestSearchOrders: {"Results": [...]}
        results = raw.get("Results")
        if isinstance(results, list):
            summary["data_count"] = len(results)
            if results:
                return "found", summary
            return "not_found", summary

        if status in ("-4", "-99") or (desc and "not found" in desc.lower()):
            summary["data_count"] = 0
            return "not_found", summary

        if any(k in raw for k in ("OrderNumber", "OrderID", "Stops")):
            summary["data_count"] = 1
            return "found", summary

        return "captured", summary

    async def _check_challenges(self, session: BrowserSession) -> None:
        block_markers = list(self.definition.block_markers) or None
        if await session.looks_blocked(block_markers):
            raise HubbardChallengeError("Hubbard Express Cloudflare or CAPTCHA challenge detected")
        try:
            if await session.is_visible(self.definition.captcha_modal_selector):
                raise HubbardChallengeError("Hubbard Express reCAPTCHA modal detected")
        except HubbardChallengeError:
            raise
        except Exception:
            pass

    async def _ensure_guest_tracking_view(self, session: BrowserSession) -> None:
        """Navigate from the e-Courier login screen to Guest Tracking if needed."""
        try:
            if await session.is_visible(self.definition.order_input_selector):
                return
            if await session.is_visible(self.definition.guest_link_selector):
                await session.click(self.definition.guest_link_selector)
                await session.wait_for_selector(self.definition.order_input_selector, timeout_s=15)
        except Exception as exc:
            logger.debug("guest tracking navigation check skipped: %s", type(exc).__name__)

    async def _post_via_browser_request(
        self,
        session: BrowserSession,
        endpoint_path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> dict[str, Any] | None:
        """Invoke e-Courier JSON endpoint using Playwright's browser context request API.

        Returns parsed JSON dict when supported by the session, or ``None`` if the
        session does not expose ``page.request``.
        """
        page = getattr(session, "page", None)
        api_req = getattr(page, "request", None) if page is not None else None
        if api_req is None:
            return None

        url = f"{self.definition.ecourier_api_base.rstrip('/')}/{endpoint_path.lstrip('/')}"
        resp = await api_req.post(url, data=payload, headers=headers, timeout=self.definition.http_timeout_s * 1000)
        body_text = await resp.text()
        resp_headers = dict(resp.headers)

        if is_cloudflare_challenge(resp.status, resp_headers, body_text):
            raise HubbardChallengeError(
                "Cloudflare challenge blocked Hubbard Express API call "
                "(run `python -m app.main assist HUBB` to refresh clearance)"
            )
        if resp.status in (401, 403):
            raise HubbardAuthError(f"Hubbard Express auth rejected (HTTP {resp.status})")
        if resp.status >= 400:
            raise RuntimeError(f"Hubbard Express API error (HTTP {resp.status})")

        data = await resp.json()
        auth_err = is_auth_error_payload(data)
        if auth_err:
            raise HubbardAuthError(auth_err)
        return data if isinstance(data, dict) else {"Results": data if isinstance(data, list) else []}

    async def _scrape_guest_via_ui(
        self,
        session: BrowserSession,
        order_number: str,
        zip_code: str,
    ) -> dict[str, Any]:
        """Fill the guest tracking form and capture the ``GuestSearchOrders`` JSON response."""
        cfg = self.definition
        await self._ensure_guest_tracking_view(session)
        await self._check_challenges(session)

        if not await session.wait_for_selector(cfg.order_input_selector, timeout_s=12):
            raise TimeoutError("Hubbard Express Order Number input not available")

        await session.fill(cfg.order_input_selector, order_number, human=False)
        if zip_code:
            await session.fill(cfg.zip_input_selector, zip_code, human=False)
        await human_delay(cfg.action_min_delay_s, cfg.action_max_delay_s)

        pattern = re.compile(cfg.response_url_pattern)
        responses = await session.capture_all(
            lambda: session.click(cfg.submit_selector),
            timeout_s=cfg.response_timeout_s,
            settle_s=cfg.idle_window_s,
            until=lambda rs: any(pattern.search(r.url) for r in rs),
        )
        await self._check_challenges(session)

        matches = [r for r in responses if pattern.search(r.url)]
        if not matches:
            raise TimeoutError("no Hubbard Express GuestSearchOrders JSON response captured")
        raw = matches[-1].json
        auth_err = is_auth_error_payload(raw)
        if auth_err:
            raise HubbardAuthError(auth_err)
        return raw if isinstance(raw, dict) else {"Results": raw if isinstance(raw, list) else []}

    async def scrape_chunk(
        self,
        session: BrowserSession,
        chunk: list[TrackingJob],
        result: ScrapeBatchResult,
    ) -> None:
        """Track one or more Hubbard Express orders using guest or authenticated e-Courier flow."""
        cfg = self.definition
        await self._check_challenges(session)

        credentials = resolve_credentials(self.runtime_config)
        tokens = resolve_session_tokens()

        for index, job in enumerate(chunk):
            if index > 0 and self.effective_inter_pro_delay_s > 0:
                await human_delay(self.effective_inter_pro_delay_s, self.effective_inter_pro_delay_s + 0.5)

            order_number = validate_order_number(self.format_pro(job.search_value))

            async with traced_step(
                9,
                "Hubbard Express order lookup",
                extra={"order_number": order_number, "authenticated": bool(tokens or credentials)},
            ):
                if tokens is not None:
                    headers = {
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                        "Referer": f"{cfg.portal_origin.rstrip('/')}/tracking?tenantId={cfg.tenant_id}",
                        **tokens.to_headers(),
                    }
                    search_payload = build_authenticated_search_payload(
                        order_number,
                        window_days=cfg.search_window_days,
                        page=1,
                        page_size=cfg.page_size,
                        show_completed=True,
                        is_order_number=False,
                    )
                    search_raw = await self._post_via_browser_request(
                        session,
                        SEARCH_ORDERS_PATH,
                        search_payload,
                        headers,
                    )
                    if search_raw is None:
                        raise HubbardAuthError(
                            "Authenticated browser session request API is unavailable"
                        )
                    orders = search_raw.get("Orders") if isinstance(search_raw, dict) else None
                    if isinstance(orders, list) and orders:
                        first_order_id = str(
                            orders[0].get("OrderID") or orders[0].get("OrderNumber") or ""
                        ).strip()
                        if first_order_id:
                            detail_raw = await self._post_via_browser_request(
                                session,
                                GET_JSON_ORDER_PATH,
                                {"OrderID": first_order_id},
                                headers,
                            )
                            self.record_pro_response(
                                job.search_value,
                                {"search": search_raw, "detail": detail_raw},
                                result,
                            )
                            continue
                    self.record_pro_response(job.search_value, search_raw, result)
                    continue

                # Guest tracking flow (requires Destination ZIP unless disabled)
                dest_zip = resolve_destination_zip(order_number)
                validated_zip = validate_zip_code(
                    dest_zip,
                    required=cfg.require_dest_zip_in_guest_mode,
                )
                payload = build_guest_search_payload(
                    order_number,
                    validated_zip,
                    page=1,
                    page_size=cfg.page_size,
                    filter_auth=cfg.filter_auth,
                )
                headers = {
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Referer": f"{cfg.portal_origin.rstrip('/')}/guest-tracking?tenantId={cfg.tenant_id}",
                }

                raw = await self._post_via_browser_request(
                    session,
                    GUEST_SEARCH_ORDERS_PATH,
                    payload,
                    headers,
                )
                if raw is None:
                    raw = await self._scrape_guest_via_ui(session, order_number, validated_zip)

                log(
                    logger,
                    logging.INFO,
                    "Hubbard Express guest tracking response received",
                    order_number=order_number,
                    result_count=len(raw.get("Results", [])) if isinstance(raw, dict) else 0,
                )
                self.record_pro_response(job.search_value, raw, result)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_hubbard_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_hubbard_activity(job, result, ctx)
