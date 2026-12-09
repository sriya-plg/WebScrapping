"""Unified TryPallet carrier scraper supporting SPEC, BATO, and future TryPallet codes."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

from app.browser.base import BrowserSession, CapturedResponse
from app.carriers.base import BaseCarrier
from app.carriers.shared.browser_actions import safe_url
from app.carriers.shared.login import LoginFailedError, ensure_logged_in
from app.carriers.trypallet.config import (
    DEFAULT_TRYPALLET_GRAPHQL_URL,
    TRYPALLET_CONFIG,
    TryPalletCompanyProfile,
    TryPalletConfig,
    resolve_trypallet_profile,
)
from app.carriers.trypallet.graphql import (
    CUSTOMER_PORTAL_ORDERS_OPERATION_NAME,
    CUSTOMER_PORTAL_ORDERS_QUERY,
    DOCUMENTS_OPERATION_NAME,
    DOCUMENTS_QUERY,
    ETA_OPERATION_NAME,
    ETA_QUERY,
    ME_OPERATION_NAME,
    ME_QUERY,
    ORDER_DETAIL_OPERATION_NAME,
    ORDER_DETAIL_QUERY,
    TRYPALLET_GRAPHQL_HEADERS,
    build_graphql_payload,
    extract_graphql_data,
    graphql_error_messages,
    is_unauthenticated_response,
    unwrap_graphql_payload,
)
from app.carriers.trypallet.mapper import (
    build_trypallet_activity,
    normalize_reference,
    parse_trypallet_envelope,
    select_matching_order,
)
from app.exceptions import ChallengeError
from app.logging_setup import log_api, log_website, register_secret
from app.models import (
    CaptureOutcome,
    CarrierConfig,
    ScrapeBatchResult,
    TrackingJob,
    TrackingResult,
)
from app.observability.artifacts import check_block_page
from app.observability.tracing import traced_step
from app.tms.payload import ActivityContext, CarrierActivityPayload

_NON_REGULAR_SHIPMENT_TYPES = frozenset({"LINE_HAUL", "ORDER_CHARGES"})
_WS_RX = re.compile(r"\s+")
_SEP_RX = re.compile(r"[\s-]+")
_LOOP_LOGIN_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_FALLBACK_LOGIN_LOCK: asyncio.Lock | None = None


def get_portal_login_lock() -> asyncio.Lock:
    """Return a shared portal-level ``asyncio.Lock`` bound to the active event loop."""
    global _FALLBACK_LOGIN_LOCK
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        if _FALLBACK_LOGIN_LOCK is None:
            _FALLBACK_LOGIN_LOCK = asyncio.Lock()
        return _FALLBACK_LOGIN_LOCK

    lock = _LOOP_LOGIN_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _LOOP_LOGIN_LOCKS[loop] = lock
    return lock


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def post_graphql(
    session: Any,
    graphql_url: str,
    query: str,
    variables: Mapping[str, Any] | None = None,
    *,
    operation_name: str | None = None,
    timeout_ms: float = 30_000.0,
) -> tuple[int, Any]:
    """Execute a GraphQL POST using the authenticated browser session context."""
    payload = build_graphql_payload(query, variables, operation_name=operation_name)
    headers = dict(TRYPALLET_GRAPHQL_HEADERS)
    if operation_name:
        headers["x-apollo-operation-name"] = operation_name

    custom_post = getattr(session, "post_graphql", None)
    if callable(custom_post):
        raw_resp = await _maybe_await(custom_post(graphql_url, payload, headers=headers))
        if isinstance(raw_resp, tuple) and len(raw_resp) == 2:
            return int(raw_resp[0]), raw_resp[1]
        return 200, raw_resp

    context = getattr(session, "context", None)
    request_ctx = getattr(context, "request", None) if context is not None else None
    post_fn = getattr(request_ctx, "post", None) if request_ctx is not None else None
    if callable(post_fn):
        resp = await _maybe_await(
            post_fn(
                graphql_url,
                data=payload,
                headers=headers,
                timeout=timeout_ms,
            )
        )
        status = int(getattr(resp, "status", 200))
        body: Any = None
        json_fn = getattr(resp, "json", None)
        if callable(json_fn):
            try:
                body = await _maybe_await(json_fn())
            except Exception:
                body = None
        if body is None:
            text_fn = getattr(resp, "text", None)
            if callable(text_fn):
                try:
                    raw_text = await _maybe_await(text_fn())
                    body = json.loads(raw_text) if raw_text else None
                except Exception:
                    body = None
        return status, body

    eval_fn = getattr(session, "evaluate", None)
    if callable(eval_fn):
        result = await _maybe_await(
            eval_fn(
                """async ([url, body, headers]) => {
                    const resp = await fetch(url, {
                        method: "POST",
                        credentials: "include",
                        headers,
                        body: JSON.stringify(body),
                    });
                    const text = await resp.text();
                    let parsed = null;
                    try { parsed = JSON.parse(text); } catch (e) {}
                    return { status: resp.status, body: parsed };
                }""",
                [graphql_url, payload, headers],
            )
        )
        if isinstance(result, Mapping):
            return int(result.get("status", 0)), result.get("body")

    raise RuntimeError("TryPallet session does not expose context.request.post or evaluate")


async def probe_session(
    session: Any,
    graphql_url: str = DEFAULT_TRYPALLET_GRAPHQL_URL,
) -> dict[str, Any] | None:
    """Return ``meAsThirdPartyUser`` payload if the session holds a valid ``appSession``, else None."""
    try:
        status, payload = await post_graphql(
            session,
            graphql_url,
            ME_QUERY,
            operation_name=ME_OPERATION_NAME,
        )
    except Exception:
        return None

    if status in (401, 403) or status >= 500:
        return None
    if is_unauthenticated_response(payload):
        return None

    user = extract_graphql_data(payload, "meAsThirdPartyUser")
    if isinstance(user, Mapping) and user.get("uuid"):
        return dict(user)
    return None


def resolve_company_uuid(
    user_payload: Mapping[str, Any] | None,
    profile: TryPalletCompanyProfile | None = None,
    *,
    carrier_code: str | None = None,
    carrier_name: str | None = None,
) -> str | None:
    """Resolve TryPallet ``companyFilter`` UUID from ``meAsThirdPartyUser`` contacts and profile."""
    contacts = user_payload.get("contacts") if isinstance(user_payload, Mapping) else None
    companies: list[Mapping[str, Any]] = []
    if isinstance(contacts, list):
        seen_ids: set[str] = set()
        for contact in contacts:
            if not isinstance(contact, Mapping):
                continue
            company = contact.get("company")
            if not isinstance(company, Mapping):
                continue
            cid = str(company.get("uuid") or "").strip()
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                companies.append(company)

    if profile is not None:
        if not companies:
            return profile.company_uuid

        target_uuid = profile.company_uuid.strip()
        for company in companies:
            if str(company.get("uuid") or "").strip() == target_uuid:
                return target_uuid

        target_scac = profile.scac.strip().upper()
        if target_scac:
            for company in companies:
                primary_scac = str(company.get("standardCarrierAlphaCode") or "").strip().upper()
                alt_scac = str(company.get("alternateStandardCarrierAlphaCode") or "").strip().upper()
                if target_scac in {primary_scac, alt_scac}:
                    return str(company["uuid"]).strip()

        target_name = profile.company_name.strip().casefold()
        if target_name:
            for company in companies:
                cname = str(company.get("name") or "").strip().casefold()
                if cname and cname == target_name:
                    return str(company["uuid"]).strip()

        target_prefix = profile.company_name_prefix.strip().casefold()
        if target_prefix:
            for company in companies:
                cname = str(company.get("name") or "").strip().casefold()
                if cname and cname.startswith(target_prefix):
                    return str(company["uuid"]).strip()

        return profile.company_uuid

    # Fallback for any dynamic TryPallet carrier code not yet listed in TRYPALLET_COMPANIES.
    if not companies:
        return None
    code_upper = str(carrier_code or "").strip().upper()
    name_cf = str(carrier_name or "").strip().casefold()
    for company in companies:
        scac = str(company.get("standardCarrierAlphaCode") or "").strip().upper()
        alt = str(company.get("alternateStandardCarrierAlphaCode") or "").strip().upper()
        cname = str(company.get("name") or "").strip().casefold()
        if code_upper and code_upper in {scac, alt}:
            return str(company["uuid"]).strip()
        if name_cf and cname and (cname == name_cf or name_cf in cname or cname in name_cf):
            return str(company["uuid"]).strip()
    if len(companies) == 1:
        return str(companies[0]["uuid"]).strip()
    return None


class TryPalletCarrier(BaseCarrier):
    """Unified TryPallet portal scraper shared across all TryPallet carrier codes."""

    definition: TryPalletConfig = TRYPALLET_CONFIG

    def __init__(
        self,
        runtime_config: CarrierConfig | None = None,
        debug_dir: str = "app/runtime/debug",
    ) -> None:
        super().__init__(runtime_config, debug_dir=debug_dir)
        self._resolved_company_uuid: str | None = None
        self._authenticated_user: dict[str, Any] | None = None

    @property
    def company_profile(self) -> TryPalletCompanyProfile | None:
        """Company profile resolved from the active backend ``CarrierConfig.carrier_code``."""
        if self.runtime_config is not None:
            return resolve_trypallet_profile(self.runtime_config.carrier_code)
        return None

    @property
    def company_uuid(self) -> str | None:
        """Confirmed TryPallet company UUID for ``CustomerPortalOrders`` filtering."""
        if self._resolved_company_uuid:
            return self._resolved_company_uuid
        profile = self.company_profile
        return profile.company_uuid if profile is not None else None

    def _effective_timezone(self, job: TrackingJob | None = None) -> str:
        profile = resolve_trypallet_profile(job.carrier.carrier_code) if job else self.company_profile
        if profile is not None:
            return profile.default_timezone
        return self.definition.default_timezone

    def _effective_strip_prefix(self) -> bool:
        profile = self.company_profile
        if profile is not None:
            return profile.station_prefix_strip
        return self.definition.station_prefix_strip

    def _job_tracking_url(self, jobs: list[TrackingJob]) -> str | None:
        return super()._job_tracking_url(jobs) or self.definition.portal_orders_url

    @staticmethod
    def _is_login_url(url: str) -> bool:
        if not url:
            return False
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "/").rstrip("/") or "/"
        if "trypallet.com" not in host:
            return False
        if path.startswith("/customer-portal"):
            return False
        return path in {"/", "/login", "/sign-in", "/signin"}

    async def _is_on_login_screen(self, session: BrowserSession) -> bool:
        cfg = self.definition.login
        user_sel = (cfg.username_selector if cfg else None) or "#email"
        pass_sel = (cfg.password_selector if cfg else None) or "#password"
        try:
            if await session.is_visible(user_sel) or await session.is_visible(pass_sel):
                return True
        except Exception:
            pass
        current_fn = getattr(session, "current_url", None)
        current = str(current_fn() or "") if callable(current_fn) else ""
        return self._is_login_url(current)

    async def _ensure_authenticated(
        self,
        session: BrowserSession,
        *,
        force_login: bool = False,
    ) -> dict[str, Any]:
        """Verify or establish a TryPallet ``appSession`` using DES-decrypted backend credentials."""
        async with get_portal_login_lock():
            if not force_login:
                user = await probe_session(session, self.definition.graphql_url)
                if user is not None:
                    self._update_authenticated_user(user)
                    return user

            user_name = self.runtime_config.user_name if self.runtime_config else None
            password = self.runtime_config.password if self.runtime_config else None
            if password is not None:
                register_secret(password.get_secret_value())

            cfg = self.definition.login
            user_sel = (cfg.username_selector if cfg else None) or "#email"
            if force_login and not await session.is_visible(user_sel):
                try:
                    await session.goto(self.definition.portal_url)
                except Exception:
                    pass

            block_markers = list(self.definition.block_markers) or None
            if await session.looks_blocked(block_markers):
                raise ChallengeError(f"TryPallet challenge detected before login for {self.code}")

            if not await self._is_on_login_screen(session):
                existing = await probe_session(session, self.definition.graphql_url)
                if existing is not None:
                    self._update_authenticated_user(existing)
                    await session.save_state()
                    return existing

            await ensure_logged_in(
                session,
                carrier_code=self.code,
                user_name=user_name,
                password=password,
                tracking_url=None,
                login_config=self.definition.login,
                block_markers=block_markers,
                response_timeout_s=self.definition.response_timeout_s,
            )

            deadline = time.monotonic() + 10.0
            while True:
                user = await probe_session(session, self.definition.graphql_url)
                if user is not None:
                    await session.save_state()
                    self._update_authenticated_user(user)
                    return user
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.25)

            raise LoginFailedError(
                f"TryPallet session cookie was not active after login for {self.code}"
            )

    def _update_authenticated_user(self, user: dict[str, Any]) -> None:
        self._authenticated_user = user
        self._resolved_company_uuid = resolve_company_uuid(
            user,
            self.company_profile,
            carrier_code=self.runtime_config.carrier_code if self.runtime_config else None,
            carrier_name=self.runtime_config.carrier_name if self.runtime_config else None,
        )

    async def _open_tracking_page(
        self,
        session: BrowserSession,
        tracking_url: str,
        secrets: list[str],
    ) -> None:
        """Open TryPallet portal, reuse cached ``appSession`` if valid, or login with backend credentials."""
        nav_started = time.monotonic()
        target_url = tracking_url or self.definition.portal_orders_url

        async with traced_step(7, "open TryPallet portal and verify session"):
            resp = await session.goto(target_url)
            final_url = safe_url(session.current_url() or "", secrets)
            status_code = getattr(resp, "status", None) if resp else 200
            page_title = ""
            page_text = ""
            if hasattr(session, "page"):
                try:
                    page_title = await session.page.title()
                except Exception:
                    pass
                try:
                    page_text = (await session.page.inner_text("body"))[:2000]
                except Exception:
                    pass

            block_reason = check_block_page(page_text, final_url, status_code, page_title)
            block_markers = list(self.definition.block_markers) or None
            if await session.looks_blocked(block_markers):
                raise ChallengeError(f"carrier challenge detected: {block_reason or 'block marker match'}")

            user: dict[str, Any] | None = None
            if not await self._is_on_login_screen(session):
                user = await probe_session(session, self.definition.graphql_url)

            if user is not None:
                self._update_authenticated_user(user)
            else:
                await self._ensure_authenticated(session, force_login=True)

        if self.definition.landing_settle_s > 0:
            await asyncio.sleep(self.definition.landing_settle_s)

        post_login_url = safe_url(session.current_url() or target_url, secrets)
        log_website(
            carrier=self.code,
            url=safe_url(target_url, secrets),
            final_url=post_login_url or safe_url(target_url, secrets),
            http_status=status_code or 200,
            duration_ms=(time.monotonic() - nav_started) * 1000,
            attempt=1,
            status="SUCCESS",
        )

    async def graphql_request(
        self,
        session: BrowserSession,
        query: str,
        variables: Mapping[str, Any] | None = None,
        *,
        operation_name: str | None = None,
        ref: str | None = None,
        record_api: bool = False,
    ) -> dict[str, Any]:
        """Run a TryPallet GraphQL query with one-shot re-auth + retry on UNAUTHENTICATED."""
        log_ref = ref or self.code
        t0 = time.monotonic()
        try:
            status, payload = await post_graphql(
                session,
                self.definition.graphql_url,
                query,
                variables,
                operation_name=operation_name,
            )
        except Exception as exc:
            elapsed_ms = (time.monotonic() - t0) * 1000
            kind = "timeout" if "timeout" in type(exc).__name__.lower() or "timeout" in str(exc).lower() else "network_error"
            log_api(
                method="POST",
                endpoint=self.definition.graphql_url,
                carrier=self.code,
                ref=log_ref,
                duration_ms=elapsed_ms,
                attempt=1,
                status="FAILED",
                failure_kind=kind,
                reason=f"{type(exc).__name__}: {exc}",
            )
            raise

        attempt_no = 1
        if status in (401, 403) or is_unauthenticated_response(payload):
            await self._ensure_authenticated(session, force_login=True)
            attempt_no = 2
            t0 = time.monotonic()
            status, payload = await post_graphql(
                session,
                self.definition.graphql_url,
                query,
                variables,
                operation_name=operation_name,
            )
            if status in (401, 403) or is_unauthenticated_response(payload):
                elapsed_ms = (time.monotonic() - t0) * 1000
                log_api(
                    method="POST",
                    endpoint=self.definition.graphql_url,
                    carrier=self.code,
                    ref=log_ref,
                    http_status=status,
                    duration_ms=elapsed_ms,
                    attempt=attempt_no,
                    status="FAILED",
                    failure_kind="auth_expired",
                    reason=f"UNAUTHENTICATED after re-auth ({operation_name or 'query'})",
                )
                raise ChallengeError(
                    f"TryPallet GraphQL remained UNAUTHENTICATED after re-auth ({operation_name or 'query'})"
                )

        elapsed_ms = (time.monotonic() - t0) * 1000
        unwrapped = unwrap_graphql_payload(payload)
        if status >= 400 or unwrapped is None:
            log_api(
                method="POST",
                endpoint=self.definition.graphql_url,
                carrier=self.code,
                ref=log_ref,
                http_status=status,
                duration_ms=elapsed_ms,
                attempt=attempt_no,
                status="FAILED",
                failure_kind="api_error",
                reason=f"HTTP {status} ({operation_name or 'query'})",
            )
            raise RuntimeError(f"TryPallet GraphQL HTTP {status} error ({operation_name or 'query'})")

        errors = graphql_error_messages(unwrapped)
        if errors and not unwrapped.get("data"):
            reason_text = "; ".join(errors)
            log_api(
                method="POST",
                endpoint=self.definition.graphql_url,
                carrier=self.code,
                ref=log_ref,
                http_status=status,
                duration_ms=elapsed_ms,
                attempt=attempt_no,
                status="FAILED",
                failure_kind="api_error",
                reason=reason_text,
            )
            raise RuntimeError(f"TryPallet GraphQL error ({operation_name or 'query'}): {reason_text}")

        if record_api:
            self.record_api_response(
                CapturedResponse(
                    url=self.definition.graphql_url,
                    status=status,
                    json=unwrapped,
                    method="POST",
                    duration_ms=elapsed_ms,
                ),
                ref=log_ref,
            )
        return unwrapped

    async def fetch_orders_paginated(
        self,
        session: BrowserSession,
        *,
        search_text: str | None = None,
        status_buckets: list[dict[str, Any]] | None = None,
        date_filters: Mapping[str, dict[str, Any]] | None = None,
        page_size: int | None = None,
        max_pages: int | None = None,
        company_uuid: str | None = None,
        ref: str | None = None,
        record_api: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch TryPallet customer portal order edges across Relay pages with UUID deduplication."""
        effective_company = company_uuid if company_uuid is not None else self.company_uuid
        effective_page_size = max(1, int(page_size if page_size is not None else self.definition.page_size))
        effective_max_pages = max(1, int(max_pages if max_pages is not None else self.definition.max_pages))

        collected: list[dict[str, Any]] = []
        seen_order_uuids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None

        for _page_num in range(effective_max_pages):
            variables: dict[str, Any] = {
                "searchText": "" if search_text is None else str(search_text),
                "first": effective_page_size,
                "after": cursor,
                "totalCount": True,
            }
            if effective_company:
                variables["companyFilter"] = effective_company
            if status_buckets is not None:
                variables["orderStatusBuckets"] = status_buckets
            if date_filters:
                for key, value in date_filters.items():
                    if value is not None:
                        variables[key] = value

            resp = await self.graphql_request(
                session,
                CUSTOMER_PORTAL_ORDERS_QUERY,
                variables,
                operation_name=CUSTOMER_PORTAL_ORDERS_OPERATION_NAME,
                ref=ref,
                record_api=record_api,
            )
            conn = extract_graphql_data(resp, "customerPortalOrders")
            if not isinstance(conn, Mapping):
                break

            raw_edges = conn.get("edges")
            if not isinstance(raw_edges, list) or not raw_edges:
                break

            for edge in raw_edges:
                if not isinstance(edge, Mapping):
                    continue
                node = edge.get("node")
                if not isinstance(node, Mapping):
                    continue
                order_uuid = str(node.get("uuid") or "").strip()
                if order_uuid:
                    if order_uuid in seen_order_uuids:
                        continue
                    seen_order_uuids.add(order_uuid)
                collected.append(dict(edge))

            page_info = conn.get("pageInfo")
            if not isinstance(page_info, Mapping):
                break
            has_next = bool(page_info.get("hasNextPage"))
            end_cursor = str(page_info.get("endCursor") or "").strip()
            if not has_next or not end_cursor or end_cursor in seen_cursors:
                break
            seen_cursors.add(end_cursor)
            cursor = end_cursor

        return collected

    async def fetch_order_detail(
        self,
        session: BrowserSession,
        order_uuid: str,
        *,
        ref: str | None = None,
    ) -> dict[str, Any] | None:
        """Fetch full StandardOrderEntity detail (including nested orderEvents)."""
        resp = await self.graphql_request(
            session,
            ORDER_DETAIL_QUERY,
            {"uuid": order_uuid},
            operation_name=ORDER_DETAIL_OPERATION_NAME,
            ref=ref,
            record_api=True,
        )
        order = extract_graphql_data(resp, "order")
        return dict(order) if isinstance(order, Mapping) else None

    async def fetch_shipment_eta(
        self,
        session: BrowserSession,
        shipment_uuid: str,
    ) -> dict[str, Any] | None:
        """Fetch optional customer-portal ETA for a shipment without failing the order."""
        try:
            resp = await self.graphql_request(
                session,
                ETA_QUERY,
                {"uuid": shipment_uuid},
                operation_name=ETA_OPERATION_NAME,
            )
            eta = extract_graphql_data(resp, "etaForCustomerPortal")
            return dict(eta) if isinstance(eta, Mapping) else None
        except Exception:
            return None

    async def fetch_shipment_documents(
        self,
        session: BrowserSession,
        shipment_uuid: str,
    ) -> list[dict[str, Any]]:
        """Fetch optional document metadata for a shipment without failing the order."""
        try:
            resp = await self.graphql_request(
                session,
                DOCUMENTS_QUERY,
                {"uuid": shipment_uuid},
                operation_name=DOCUMENTS_OPERATION_NAME,
            )
            shipment = extract_graphql_data(resp, "shipmentV2")
            if not isinstance(shipment, Mapping):
                return []
            raw_docs = shipment.get("documents")
            if not isinstance(raw_docs, list):
                return []
            return [
                dict(doc)
                for doc in raw_docs
                if isinstance(doc, Mapping) and doc.get("isDeleted") is not True
            ]
        except Exception:
            return []

    @staticmethod
    def _regular_shipment_uuids(order_data: Mapping[str, Any] | None) -> list[str]:
        if not isinstance(order_data, Mapping):
            return []
        shipments = order_data.get("shipments")
        if not isinstance(shipments, list):
            return []

        regular_ids: list[str] = []
        fallback_ids: list[str] = []
        seen: set[str] = set()
        for shipment in shipments:
            if not isinstance(shipment, Mapping):
                continue
            ship_uuid = str(shipment.get("uuid") or "").strip()
            if not ship_uuid or ship_uuid in seen:
                continue
            seen.add(ship_uuid)
            fallback_ids.append(ship_uuid)
            ship_type = str(shipment.get("shipmentType") or "REGULAR").strip().upper()
            legs = shipment.get("legs")
            if ship_type not in _NON_REGULAR_SHIPMENT_TYPES and isinstance(legs, list) and legs:
                regular_ids.append(ship_uuid)
        return regular_ids or fallback_ids

    async def fetch_order_extras(
        self,
        session: BrowserSession,
        order_data: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]] | None]:
        """Optionally fetch shipment ETAs and documents for an order safely."""
        shipment_uuids = self._regular_shipment_uuids(order_data)
        eta_by_shipment: dict[str, Any] = {}
        documents: list[dict[str, Any]] | None = [] if self.definition.fetch_documents else None
        seen_doc_uuids: set[str] = set()

        for ship_uuid in shipment_uuids:
            if self.definition.fetch_eta:
                eta = await self.fetch_shipment_eta(session, ship_uuid)
                if eta:
                    eta_by_shipment[ship_uuid] = eta
            if self.definition.fetch_documents and documents is not None:
                ship_docs = await self.fetch_shipment_documents(session, ship_uuid)
                for doc in ship_docs:
                    doc_uuid = str(doc.get("uuid") or "").strip()
                    if doc_uuid and doc_uuid in seen_doc_uuids:
                        continue
                    if doc_uuid:
                        seen_doc_uuids.add(doc_uuid)
                    documents.append(doc)

        return (eta_by_shipment or None), documents

    def build_search_candidates(self, job: TrackingJob) -> list[str]:
        """Return ordered, deduplicated search terms tailored to the resolved TryPallet carrier."""
        profile = resolve_trypallet_profile(job.carrier.carrier_code) or self.company_profile
        strip_prefix = profile.station_prefix_strip if profile else self.definition.station_prefix_strip
        include_compact = bool(profile and profile.compact_candidates)

        candidates: list[str] = []
        seen: set[str] = set()

        def _add(value: str | None) -> None:
            collapsed = _WS_RX.sub(" ", str(value or "").strip())
            if not collapsed:
                return
            key = collapsed.casefold()
            if key not in seen:
                seen.add(key)
                candidates.append(collapsed)

        raw = str(job.search_value or "").strip()
        _add(raw)
        if strip_prefix and raw:
            _add(normalize_reference(raw, strip_station_prefix=True))
        if include_compact:
            for base in list(candidates):
                _add(_SEP_RX.sub("", base))
        return candidates

    def classify_raw(self, raw: Any) -> tuple[CaptureOutcome, dict[str, Any]]:
        """Classify a TryPallet raw payload envelope as found or not_found."""
        if raw is None or raw == [] or raw == {}:
            return "not_found", {
                "data_count": 0,
                "error_message": "shipment not found on TryPallet",
            }
        if isinstance(raw, Mapping):
            if raw.get("not_found") is True:
                return "not_found", {
                    "data_count": 0,
                    "error_message": str(
                        raw.get("error_message") or "shipment not found on TryPallet"
                    ),
                }
            if "order" in raw:
                order = raw.get("order")
                if isinstance(order, Mapping) and order:
                    return "found", {"data_count": 1}
                return "not_found", {
                    "data_count": 0,
                    "error_message": str(
                        raw.get("error_message") or "shipment not found on TryPallet"
                    ),
                }
            return "found", {"data_count": 1}
        return super().classify_raw(raw)

    async def scrape_chunk(
        self,
        session: BrowserSession,
        chunk: list[TrackingJob],
        result: ScrapeBatchResult,
    ) -> None:
        """Search, rank, fetch details, and record each job in a TryPallet chunk."""
        detail_cache: dict[str, dict[str, Any]] = {}
        strip_prefix = self._effective_strip_prefix()

        for idx, job in enumerate(chunk):
            if idx > 0 and self.effective_inter_pro_delay_s > 0:
                await asyncio.sleep(self.effective_inter_pro_delay_s)

            matched_node: dict[str, Any] | None = None
            candidates = self.build_search_candidates(job)
            for candidate_idx, candidate in enumerate(candidates):
                is_last_candidate = candidate_idx == len(candidates) - 1
                edges = await self.fetch_orders_paginated(
                    session,
                    search_text=candidate,
                    ref=job.search_value,
                    record_api=is_last_candidate,
                )
                matched_node = select_matching_order(
                    edges,
                    job.search_value,
                    strip_station_prefix=strip_prefix,
                )
                if matched_node is None and candidate.casefold() != job.search_value.strip().casefold():
                    matched_node = select_matching_order(
                        edges,
                        candidate,
                        strip_station_prefix=strip_prefix,
                    )
                if matched_node is not None:
                    break

            if matched_node is None:
                self.record_pro_response(job.search_value, [], result)
                continue

            order_uuid = str(matched_node.get("uuid") or "").strip()
            if order_uuid and order_uuid in detail_cache:
                bundle = detail_cache[order_uuid]
            else:
                order_detail = (
                    await self.fetch_order_detail(session, order_uuid, ref=job.search_value)
                    if order_uuid
                    else None
                )
                if order_detail is None:
                    order_detail = dict(matched_node)
                eta_data, documents = await self.fetch_order_extras(session, order_detail)
                bundle = {
                    "order": order_detail,
                    "eta": eta_data,
                    "documents": documents,
                }
                if order_uuid:
                    detail_cache[order_uuid] = bundle

            self.record_pro_response(job.search_value, bundle, result)

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        """Parse a captured TryPallet raw envelope or not-found sentinel."""
        profile = resolve_trypallet_profile(job.carrier.carrier_code) or self.company_profile
        resolved_code = profile.code if profile is not None else self.code
        return parse_trypallet_envelope(
            raw,
            job,
            carrier_code=resolved_code,
            default_timezone=self._effective_timezone(job),
            order_status_map=self.definition.order_status_map or None,
            detailed_status_map=self.definition.detailed_status_map or None,
        )

    def build_activity_payload(
        self,
        job: TrackingJob,
        result: TrackingResult | None,
        ctx: ActivityContext | None = None,
        *,
        status: str | None = None,
        ml_start: datetime | None = None,
        ml_end: datetime | None = None,
        error_message: str | None = None,
    ) -> CarrierActivityPayload:
        """Build a validated 16-key TMS AddCarrierActivity payload via TryPallet mapper."""
        return build_trypallet_activity(
            job,
            result,
            ctx,
            status=status,
            ml_start=ml_start,
            ml_end=ml_end,
            error_message=error_message,
        )
