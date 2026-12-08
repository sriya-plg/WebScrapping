"""Direct HTTP API scraper for 5th Dimension Logistix (e-Courier Customer Portal)."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import date, timedelta
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import httpx

from app.browser.base import BrowserProvider, BrowserSession
from app.carriers.base import BaseCarrier
from app.carriers.fifth_dimension.config import (
    FIFTH_DIMENSION_CONFIG,
    FifthDimensionConfig,
)
from app.carriers.fifth_dimension.mapper import (
    build_fifth_dimension_activity,
    parse_fifth_dimension_response,
)
from app.carriers.shared.parsing import clean_pro
from app.logging_setup import carrier_var, client_var, log_api, log_pro_entry, register_secret
from app.models import CaptureOutcome, ScrapeBatchResult, TrackingJob, TrackingResult
from app.tms.payload import ActivityContext, CarrierActivityPayload

_TENANT_SUBDOMAIN_RE = re.compile(r"^([a-z0-9-]+)\.e-courier\.com$", re.IGNORECASE)
_BINARY_FIELDS = frozenset({"@PodSign", "PodSign", "@Image", "Image", "@Document", "Document"})


def _resolve_tenant(tracking_url: str | None, default_tenant: str) -> str:
    """Extract e-Courier short tenant name from a tracking URL when present."""
    if not tracking_url:
        return default_tenant
    try:
        parsed = urlparse(tracking_url)
        query = parse_qs(parsed.query)
        for key in ("tenant", "website", "shortName"):
            vals = query.get(key)
            if vals and vals[0].strip():
                return vals[0].strip()
        host = (parsed.hostname or "").strip().lower()
        match = _TENANT_SUBDOMAIN_RE.match(host)
        if match and match.group(1) not in ("portal", "www", "budtest"):
            return match.group(1)
    except Exception:
        pass
    return default_tenant


def _strip_large_blobs(obj: Any) -> Any:
    """Remove base64 signature/document payloads so logs and stored raw_data stay compact."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for key, value in obj.items():
            if key in _BINARY_FIELDS and isinstance(value, str) and len(value) > 256:
                cleaned[key] = f"<omitted {len(value)} chars>"
            else:
                cleaned[key] = _strip_large_blobs(value)
        return cleaned
    if isinstance(obj, list):
        return [_strip_large_blobs(item) for item in obj]
    return obj


def _extract_customer_ids(payload: Any, default_customer_id: str | None) -> list[str]:
    """Extract all CustomerID values from e-Courier GetCustomers response."""
    ids: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in seen:
            seen.add(text)
            ids.append(text)

    if default_customer_id:
        add(default_customer_id)

    rows: list[Any] = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ("Customers", "Customer", "items", "data", "Results"):
            candidate = payload.get(key)
            if isinstance(candidate, list):
                rows = candidate
                break
            if isinstance(candidate, dict):
                for sub_key in ("Customer", "items"):
                    if isinstance(candidate.get(sub_key), list):
                        rows = candidate[sub_key]
                        break
                    if isinstance(candidate.get(sub_key), dict):
                        rows = [candidate[sub_key]]
                        break

    for row in rows:
        if isinstance(row, dict):
            add(row.get("CustomerID") or row.get("@CustomerID") or row.get("id"))
        elif row not in (None, ""):
            add(row)

    return ids


def _select_matching_order(orders: list[dict[str, Any]], normalized_target: str) -> dict[str, Any] | None:
    """Pick the best matching order from SearchOrders results for the requested reference."""
    if not orders:
        return None
    for order in orders:
        for field in ("OrderNumber", "OrderID", "OrderAuth", "OtherReference", "OrderAlias"):
            candidate = clean_pro(order.get(field), strip_spaces_dashes=True).casefold()
            if candidate and candidate == normalized_target:
                return order
    return orders[0]


class FifthDimensionCarrier(BaseCarrier):
    """5th Dimension Logistix integration via direct e-Courier `.asmx` JSON API."""

    definition: FifthDimensionConfig = FIFTH_DIMENSION_CONFIG

    def __init__(
        self,
        runtime_config=None,
        debug_dir: str = "app/runtime/debug",
        *,
        http_client_factory: Callable[[str, float], httpx.AsyncClient] | None = None,
    ) -> None:
        super().__init__(runtime_config=runtime_config, debug_dir=debug_dir)
        self._http_client_factory = http_client_factory

    def _make_client(self, base_url: str) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory(base_url, self.definition.request_timeout_s)
        return httpx.AsyncClient(
            base_url=base_url,
            timeout=self.definition.request_timeout_s,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )

    async def _post_json(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: dict[str, Any],
        headers: dict[str, str] | None = None,
        *,
        log_ref: str = "-",
    ) -> Any:
        attempts = max(1, self.definition.retry_attempts)
        last_exc: Exception | None = None
        full_endpoint = f"{str(client.base_url).rstrip('/')}{endpoint}"
        for attempt in range(attempts):
            attempt_no = attempt + 1
            started = time.monotonic()
            try:
                response = await client.post(endpoint, json=payload, headers=headers)
            except httpx.TimeoutException as exc:
                last_exc = exc
                log_api(
                    method="POST",
                    endpoint=full_endpoint,
                    carrier=self.code,
                    ref=log_ref,
                    http_status=None,
                    duration_ms=(time.monotonic() - started) * 1000,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="timeout",
                    reason=f"{type(exc).__name__}: {exc}",
                )
                if attempt + 1 >= attempts:
                    raise RuntimeError(f"e-Courier {endpoint} request failed: {type(exc).__name__}") from exc
                await asyncio.sleep(min(2**attempt, 8))
                continue
            except httpx.NetworkError as exc:
                last_exc = exc
                log_api(
                    method="POST",
                    endpoint=full_endpoint,
                    carrier=self.code,
                    ref=log_ref,
                    http_status=None,
                    duration_ms=(time.monotonic() - started) * 1000,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="network_error",
                    reason=f"{type(exc).__name__}: {exc}",
                )
                if attempt + 1 >= attempts:
                    raise RuntimeError(f"e-Courier {endpoint} request failed: {type(exc).__name__}") from exc
                await asyncio.sleep(min(2**attempt, 8))
                continue

            duration_ms = (time.monotonic() - started) * 1000
            if response.status_code >= 500 and attempt + 1 < attempts:
                log_api(
                    method="POST",
                    endpoint=full_endpoint,
                    carrier=self.code,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason=f"HTTP {response.status_code}",
                )
                await asyncio.sleep(min(2**attempt, 8))
                continue
            if response.is_error:
                log_api(
                    method="POST",
                    endpoint=full_endpoint,
                    carrier=self.code,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason=f"HTTP {response.status_code}",
                )
                raise RuntimeError(f"e-Courier {endpoint} returned HTTP {response.status_code}")
            try:
                body = response.json()
            except ValueError as exc:
                log_api(
                    method="POST",
                    endpoint=full_endpoint,
                    carrier=self.code,
                    ref=log_ref,
                    http_status=response.status_code,
                    duration_ms=duration_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="api_error",
                    reason="non-JSON response",
                )
                raise RuntimeError(f"e-Courier {endpoint} returned non-JSON response") from exc

            log_api(
                method="POST",
                endpoint=full_endpoint,
                carrier=self.code,
                ref=log_ref,
                http_status=response.status_code,
                duration_ms=duration_ms,
                attempt=attempt_no,
                status="SUCCESS",
                response_body=_strip_large_blobs(body),
            )
            return body

        raise RuntimeError(f"e-Courier {endpoint} request failed") from last_exc

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        if isinstance(raw, dict):
            if "search" in raw or "order" in raw:
                has_data = bool(raw.get("order") or raw.get("search"))
                return ("found" if has_data else "not_found"), {"data_count": 1 if has_data else 0}
            if "Orders" in raw:
                orders = raw.get("Orders") or []
                return ("found" if orders else "not_found"), {"data_count": len(orders)}
            if "Order" in raw:
                has_order = bool(raw.get("Order"))
                return ("found" if has_order else "not_found"), {"data_count": 1 if has_order else 0}
        return super().classify_raw(raw)

    async def track_batch(self, provider: BrowserProvider, jobs: list[TrackingJob]) -> ScrapeBatchResult:
        """Track a batch via e-Courier JSON endpoints without launching a browser."""
        _ = provider  # Unused: direct HTTP API bypasses portal Cloudflare challenges.
        result = ScrapeBatchResult(requested=[job.search_value for job in jobs])
        if not jobs:
            return result

        config = jobs[0].carrier
        if self.runtime_config is None:
            self.runtime_config = config

        client_var.set(self.client_name)
        carrier_var.set(self.code)

        username = (config.user_name or "").strip()
        password = config.password.get_secret_value() if config.password else ""
        secrets = [value for value in (username, password) if value]

        tracking_url = self._job_tracking_url(jobs)
        tenant = _resolve_tenant(tracking_url, self.definition.tenant_name)
        api_base_url = self.definition.api_base_url_template.format(tenant=tenant)

        try:
            if not username or not password:
                raise ValueError("e-Courier credentials (user_name and password) are required")

            async with self._make_client(api_base_url) as client:
                # 1. Authenticate -> obtain UserGUID and DefaultCustomerID
                login_data = await self._post_json(
                    client,
                    "/Login",
                    {
                        "username": username,
                        "password": password,
                        "website": tenant,
                        "loginmode": self.definition.login_mode,
                    },
                    log_ref=config.carrier_code,
                )
                if not isinstance(login_data, dict) or not login_data.get("UserGUID"):
                    status_val = login_data.get("status") if isinstance(login_data, dict) else None
                    raise RuntimeError(f"e-Courier login failed (status={status_val!r})")

                user_guid = str(login_data["UserGUID"]).strip()
                register_secret(user_guid)
                secrets.append(user_guid)
                default_customer_id = str(login_data.get("DefaultCustomerID") or "").strip()

                auth_headers = {
                    "userguid": user_guid,
                    "customerid": default_customer_id,
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                }

                # 2. Discover all linked CustomerIDs (orders may live under secondary accounts)
                customers_data = await self._post_json(
                    client,
                    "/GetCustomers",
                    {"CustomerID": "All"},
                    headers=auth_headers,
                    log_ref=config.carrier_code,
                )
                customer_ids = _extract_customer_ids(customers_data, default_customer_id)

                today = date.today()
                from_date = (today - timedelta(days=self.definition.lookback_days)).strftime("%m/%d/%Y")
                to_date = (today + timedelta(days=self.definition.lookahead_days)).strftime("%m/%d/%Y")

                # 3. Search each reference and fetch full order details
                for index, job in enumerate(jobs):
                    if index and self.effective_inter_pro_delay_s > 0:
                        await asyncio.sleep(self.effective_inter_pro_delay_s)
                    pro = job.search_value
                    keyword = self.format_pro(pro)
                    try:
                        search_payload: dict[str, Any] = {
                            "Keyword": keyword,
                            "FromDate": from_date,
                            "ToDate": to_date,
                            "Page": 1,
                            "PageSize": self.definition.page_size,
                            "ShowCompleted": False,
                            "IsOrderNumber": False,
                        }
                        if customer_ids:
                            search_payload["CustomerIDs"] = customer_ids

                        search_resp = await self._post_json(
                            client,
                            "/SearchOrders",
                            search_payload,
                            headers=auth_headers,
                            log_ref=pro,
                        )
                        orders = (
                            [o for o in (search_resp.get("Orders") or []) if isinstance(o, dict)]
                            if isinstance(search_resp, dict)
                            else []
                        )
                        matched = _select_matching_order(orders, self.normalize_pro(pro))
                        if matched is None:
                            log_pro_entry(
                                carrier=self.code,
                                pros=[pro],
                                entry_status="SUCCESS",
                                submit_status="SUCCESS",
                                attempt=1,
                            )
                            self.record_pro_response(pro, {"search": None, "order": None}, result)
                            continue

                        order_id = str(matched.get("OrderID") or matched.get("OrderNumber") or "").strip()
                        detail_resp: Any = None
                        if order_id:
                            try:
                                detail_resp = await self._post_json(
                                    client,
                                    "/GetJsonOrder",
                                    {"OrderID": order_id},
                                    headers=auth_headers,
                                    log_ref=pro,
                                )
                            except Exception:
                                pass

                        log_pro_entry(
                            carrier=self.code,
                            pros=[pro],
                            entry_status="SUCCESS",
                            submit_status="SUCCESS",
                            attempt=1,
                        )
                        combined = _strip_large_blobs({"search": matched, "order": detail_resp})
                        self.record_pro_response(pro, combined, result)
                    except Exception as exc:
                        await self._record_failure(
                            None,
                            exc,
                            stage="api_lookup",
                            default_step="ecourier_search",
                            pros_label=pro,
                            is_single_pro=True,
                            secrets=secrets,
                            result=result,
                        )
        except Exception as exc:
            await self._record_failure(
                None,
                exc,
                stage="setup",
                default_step="ecourier_login",
                pros_label=",".join(result.requested),
                is_single_pro=False,
                secrets=secrets,
                result=result,
            )

        received_keys = {self.normalize_pro(key) for key in result.received}
        result.missing = [
            pro for pro in result.requested if self.normalize_pro(pro) not in received_keys
        ]
        for pro in result.missing:
            if pro not in result.outcomes:
                if result.errors or result.failed_step:
                    result.outcomes[pro] = "error"
                    result.summaries[pro] = {
                        "error_type": result.error_type
                        or (result.errors[0]["type"] if result.errors else "Error"),
                        "error_message": result.error_message
                        or (result.errors[0]["message"] if result.errors else "api error"),
                        "failed_step": result.failed_step or "ecourier_api",
                    }
                else:
                    result.outcomes[pro] = "missing"
                    result.summaries[pro] = {"error_message": "no carrier JSON captured for PRO"}

        return result

    async def scrape_chunk(
        self,
        session: BrowserSession,
        chunk: list[TrackingJob],
        result: ScrapeBatchResult,
    ) -> None:
        raise NotImplementedError("FifthDimensionCarrier uses direct HTTP API in track_batch()")

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        return parse_fifth_dimension_response(raw, job)

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext,
    ) -> CarrierActivityPayload:
        return build_fifth_dimension_activity(job, result, ctx)
