"""Self-contained Hubbard Express Air Freight (HUBB) carrier plugin.

Integrates with the Hubbard Express e-Courier portal inside Playwright so browser
Cloudflare Turnstile clearance is shared with API requests, supporting:
  1. Authenticated tracking via backend DES-decrypted ``CarrierConfig`` credentials:
     ``Login`` -> ``SearchOrders`` -> ``GetJsonOrder``.
  2. Guest tracking via ``GuestSearchOrders`` (request or UI fallback) when no credentials exist.
"""
from __future__ import annotations

import re
import time
from typing import Any

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.hubbard_express.auth import (
    HubbardCredentials,
    HubbardSessionTokens,
    resolve_credentials,
    resolve_destination_zip,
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
    LOGIN_PATH,
    SEARCH_ORDERS_PATH,
    HubbardExpressConfig,
)
from app.carriers.hubbard_express.exceptions import (
    HubbardAuthError,
    HubbardChallengeError,
)
from app.carriers.hubbard_express.mapper import (
    _attr,
    _select_best_order_from_list,
    build_hubbard_activity,
    parse_hubbard_response,
)
from app.carriers.shared.browser_actions import human_delay
from app.logging_setup import log_api, register_secret
from app.models import (
    CaptureOutcome,
    CarrierConfig,
    ScrapeBatchResult,
    TrackingJob,
    TrackingResult,
)
from app.observability.tracing import traced_step
from app.tms.payload import ActivityContext, CarrierActivityPayload


class HubbardExpressCarrier(BaseCarrier):
    """Hubbard Express Air Freight (HUBB, ID 577) carrier plugin."""

    definition: HubbardExpressConfig = HUBBARD_EXPRESS_CONFIG

    def __init__(
        self,
        runtime_config: CarrierConfig | None = None,
        debug_dir: str = "app/runtime/debug",
    ) -> None:
        super().__init__(runtime_config, debug_dir=debug_dir)
        self._cached_tokens: HubbardSessionTokens | None = None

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

        if "detail" in raw or "search" in raw:
            detail = raw.get("detail")
            if isinstance(detail, dict) and isinstance(detail.get("Order"), dict):
                summary["data_count"] = 1
                return "found", summary
            if raw.get("search") is not None:
                return self.classify_raw(raw["search"])

        if isinstance(raw.get("Order"), dict) and raw["Order"]:
            summary["data_count"] = 1
            return "found", summary

        orders = raw.get("Orders")
        if isinstance(orders, list):
            summary["data_count"] = len(orders)
            return ("found" if orders else "not_found"), summary

        results = raw.get("Results")
        if isinstance(results, list):
            summary["data_count"] = len(results)
            return ("found" if results else "not_found"), summary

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
        except Exception:
            pass

    @staticmethod
    def _request_api(session: BrowserSession) -> Any:
        page = getattr(session, "page", None)
        api_req = getattr(page, "request", None) if page is not None else None
        if api_req is not None:
            return api_req
        context = getattr(session, "context", None)
        return getattr(context, "request", None) if context is not None else None

    async def _post_via_browser_request(
        self,
        session: BrowserSession,
        endpoint_path: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        *,
        ref: str | None = None,
        record_api: bool = True,
    ) -> dict[str, Any] | None:
        """Invoke e-Courier JSON endpoint using Playwright's browser request API."""
        api_req = self._request_api(session)
        if api_req is None:
            return None

        url = f"{self.definition.ecourier_api_base.rstrip('/')}/{endpoint_path.lstrip('/')}"
        log_ref = ref or self.code
        t0 = time.monotonic()
        try:
            resp = await api_req.post(
                url,
                data=payload,
                headers=headers,
                timeout=self.definition.http_timeout_s * 1000,
            )
        except Exception as exc:
            elapsed_ms = (time.monotonic() - t0) * 1000
            kind = "timeout" if "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower() else "network_error"
            log_api(
                method="POST",
                endpoint=url,
                carrier=self.code,
                ref=log_ref,
                duration_ms=elapsed_ms,
                attempt=1,
                status="FAILED",
                failure_kind=kind,
                reason=f"{type(exc).__name__}: {exc}",
            )
            raise

        elapsed_ms = (time.monotonic() - t0) * 1000
        body_text = await resp.text()
        resp_headers = dict(resp.headers)

        if is_cloudflare_challenge(resp.status, resp_headers, body_text):
            log_api(
                method="POST",
                endpoint=url,
                carrier=self.code,
                ref=log_ref,
                http_status=resp.status,
                duration_ms=elapsed_ms,
                attempt=1,
                status="FAILED",
                failure_kind="challenge_blocked",
                reason="Cloudflare challenge blocked e-Courier API",
            )
            raise HubbardChallengeError(
                "Cloudflare challenge blocked Hubbard Express API call "
                "(run `python -m app.main assist HUBB` to refresh clearance)"
            )
        if resp.status in (401, 403):
            log_api(
                method="POST",
                endpoint=url,
                carrier=self.code,
                ref=log_ref,
                http_status=resp.status,
                duration_ms=elapsed_ms,
                attempt=1,
                status="FAILED",
                failure_kind="auth_expired",
                reason=f"HTTP {resp.status}",
            )
            raise HubbardAuthError(f"Hubbard Express auth rejected (HTTP {resp.status})")
        if resp.status >= 400:
            log_api(
                method="POST",
                endpoint=url,
                carrier=self.code,
                ref=log_ref,
                http_status=resp.status,
                duration_ms=elapsed_ms,
                attempt=1,
                status="FAILED",
                failure_kind="api_error",
                reason=f"HTTP {resp.status}",
            )
            raise RuntimeError(f"Hubbard Express API error (HTTP {resp.status})")

        data = await resp.json()
        auth_err = is_auth_error_payload(data)
        if auth_err:
            log_api(
                method="POST",
                endpoint=url,
                carrier=self.code,
                ref=log_ref,
                http_status=resp.status,
                duration_ms=elapsed_ms,
                attempt=1,
                status="FAILED",
                failure_kind="auth_expired",
                reason=auth_err,
            )
            raise HubbardAuthError(auth_err)

        normalized = data if isinstance(data, dict) else {"Results": data if isinstance(data, list) else []}
        if record_api:
            self.record_api_response(
                CapturedResponse(
                    url=url,
                    status=resp.status,
                    json=normalized,
                    method="POST",
                    duration_ms=elapsed_ms,
                ),
                ref=log_ref,
            )
        return normalized

    async def _login_via_browser_request(
        self,
        session: BrowserSession,
        credentials: HubbardCredentials,
    ) -> HubbardSessionTokens | None:
        """Authenticate against e-Courier ``Login`` inside the Playwright browser context."""
        register_secret(credentials.password)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": f"{self.definition.portal_origin.rstrip('/')}/login?tenantId={self.definition.tenant_id}",
        }
        data = await self._post_via_browser_request(
            session,
            LOGIN_PATH,
            {
                "UserName": credentials.username,
                "Password": credentials.password,
            },
            headers,
            ref=self.code,
            record_api=False,
        )
        if data is None:
            return None

        user_guid = str(data.get("UserGUID") or data.get("userguid") or "").strip()
        customer_id = str(data.get("CustomerID") or data.get("customerid") or "").strip()
        if not user_guid:
            reason = str(data.get("StatusDescription") or "login did not return UserGUID")
            raise HubbardAuthError(f"Hubbard Express login failed: {reason}")
        register_secret(user_guid)
        tokens = HubbardSessionTokens(user_guid=user_guid, customer_id=customer_id)
        self._cached_tokens = tokens
        return tokens

    async def _scrape_authenticated_order(
        self,
        session: BrowserSession,
        order_number: str,
        tokens: HubbardSessionTokens | None,
        credentials: HubbardCredentials | None,
    ) -> Any:
        cfg = self.definition
        active_tokens = tokens or self._cached_tokens
        if active_tokens is None and credentials is not None:
            active_tokens = await self._login_via_browser_request(session, credentials)

        if active_tokens is None:
            raise HubbardAuthError(
                "Authenticated browser session request API is unavailable"
            )

        def _auth_headers(tok: HubbardSessionTokens) -> dict[str, str]:
            return {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Referer": f"{cfg.portal_origin.rstrip('/')}/tracking?tenantId={cfg.tenant_id}",
                **tok.to_headers(),
            }

        search_payload = build_authenticated_search_payload(
            order_number,
            window_days=cfg.search_window_days,
            page=1,
            page_size=cfg.page_size,
            show_completed=True,
            is_order_number=False,
        )

        try:
            search_raw = await self._post_via_browser_request(
                session,
                SEARCH_ORDERS_PATH,
                search_payload,
                _auth_headers(active_tokens),
                ref=order_number,
            )
        except HubbardAuthError:
            if credentials is None:
                raise
            self._cached_tokens = None
            active_tokens = await self._login_via_browser_request(session, credentials)
            if active_tokens is None:
                raise
            search_raw = await self._post_via_browser_request(
                session,
                SEARCH_ORDERS_PATH,
                search_payload,
                _auth_headers(active_tokens),
                ref=order_number,
            )

        if search_raw is None:
            raise HubbardAuthError("Authenticated browser session request API is unavailable")

        orders = search_raw.get("Orders") if isinstance(search_raw, dict) else None
        if isinstance(orders, list) and orders:
            chosen = _select_best_order_from_list(
                [o for o in orders if isinstance(o, dict)],
                order_number,
            )
            order_id = str(_attr(chosen, "OrderID", "OrderNumber") or "").strip()
            if order_id:
                detail_raw = await self._post_via_browser_request(
                    session,
                    GET_JSON_ORDER_PATH,
                    {"OrderID": order_id},
                    _auth_headers(active_tokens),
                    ref=order_number,
                )
                return {"search": search_raw, "detail": detail_raw}

        return search_raw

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
        chosen = matches[-1]
        self.record_api_response(chosen, order_number)
        raw = chosen.json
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
        """Track one or more Hubbard Express orders using authenticated or guest e-Courier flow."""
        cfg = self.definition
        await self._check_challenges(session)

        credentials = resolve_credentials(self.runtime_config)

        for index, job in enumerate(chunk):
            if index > 0 and self.effective_inter_pro_delay_s > 0:
                await human_delay(self.effective_inter_pro_delay_s, self.effective_inter_pro_delay_s + 0.5)

            order_number = validate_order_number(self.format_pro(job.search_value))

            async with traced_step(9, "Hubbard Express order lookup"):
                if credentials is not None:
                    raw_auth = await self._scrape_authenticated_order(
                        session,
                        order_number,
                        None,
                        credentials,
                    )
                    self.record_pro_response(job.search_value, raw_auth, result)
                    continue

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
                    ref=order_number,
                )
                if raw is None:
                    raw = await self._scrape_guest_via_ui(session, order_number, validated_zip)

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
