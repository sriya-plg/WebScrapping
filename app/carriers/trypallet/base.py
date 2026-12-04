"""Shared BaseTryPalletCarrier implementation for all TryPallet-hosted carriers."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from app.browser.base import BrowserSession
from app.carriers.base import BaseCarrier
from app.carriers.trypallet.auth import (
    TryPalletCredentials,
    _login_trypallet_unlocked,
    get_portal_login_lock,
    is_login_page,
    post_graphql,
    probe_session,
    resolve_company_uuid,
    resolve_credentials,
    safe_goto,
)
from app.carriers.trypallet.config import TryPalletCarrierDefinition
from app.carriers.trypallet.graphql import (
    CUSTOMER_PORTAL_ORDERS_OPERATION_NAME,
    CUSTOMER_PORTAL_ORDERS_QUERY,
    DOCUMENTS_OPERATION_NAME,
    DOCUMENTS_QUERY,
    ETA_OPERATION_NAME,
    ETA_QUERY,
    ORDER_DETAIL_OPERATION_NAME,
    ORDER_DETAIL_QUERY,
    extract_graphql_data,
    graphql_error_messages,
    is_unauthenticated_response,
    unwrap_graphql_payload,
)
from app.carriers.trypallet.mapper import (
    build_trypallet_activity,
    normalize_reference,
    parse_trypallet_order,
    select_matching_order,
)
from app.carriers.shared.browser_actions import safe_url
from app.core.diagnostics import traced_step
from app.core.exceptions import ChallengeError
from app.logging_setup import log
from app.models import (
    CaptureOutcome,
    CarrierConfig,
    ScrapeBatchResult,
    TrackingJob,
    TrackingResult,
)
from app.tms.payload import ActivityContext, CarrierActivityPayload

logger = logging.getLogger(__name__)

_NON_REGULAR_SHIPMENT_TYPES = frozenset({"LINE_HAUL", "ORDER_CHARGES"})


class BaseTryPalletCarrier(BaseCarrier):
    """Reusable carrier scraper for carriers served via the TryPallet customer portal."""

    definition: TryPalletCarrierDefinition

    def __init__(
        self,
        runtime_config: CarrierConfig | None = None,
        debug_dir: str = "app/runtime/debug",
    ) -> None:
        super().__init__(runtime_config, debug_dir=debug_dir)
        self._resolved_company_uuid: str | None = None
        self._authenticated_user: dict[str, Any] | None = None

    @property
    def company_uuid(self) -> str:
        """Confirmed TryPallet company UUID for GraphQL filtering."""
        return self._resolved_company_uuid or self.definition.company_uuid

    def _job_tracking_url(self, jobs: list[TrackingJob]) -> str | None:
        return super()._job_tracking_url(jobs) or self.definition.portal_orders_url

    def _resolve_credentials(self) -> TryPalletCredentials | None:
        return resolve_credentials(self.runtime_config, self.code)

    async def _ensure_authenticated(
        self,
        session: BrowserSession,
        *,
        force_login: bool = False,
    ) -> dict[str, Any]:
        """Verify or re-establish an authenticated TryPallet session under a shared lock."""
        async with get_portal_login_lock():
            if not force_login:
                user = await probe_session(session, self.definition.graphql_url)
                if user is not None:
                    self._authenticated_user = user
                    self._resolved_company_uuid = resolve_company_uuid(user, self.definition)
                    return user

            creds = self._resolve_credentials()
            if creds is None:
                raise ChallengeError(
                    f"TryPallet credentials are not configured for carrier {self.code}"
                )

            user = await _login_trypallet_unlocked(
                session,
                portal_url=self.definition.portal_url,
                graphql_url=self.definition.graphql_url,
                username=creds.username,
                password=creds.password,
                block_markers=self.definition.block_markers,
            )
            self._authenticated_user = user
            self._resolved_company_uuid = resolve_company_uuid(user, self.definition)
            return user

    async def _open_tracking_page(
        self,
        session: BrowserSession,
        tracking_url: str,
        secrets: list[str],
    ) -> None:
        """Open the TryPallet portal, reuse cached session state, or re-authenticate."""
        target_url = tracking_url or self.definition.portal_orders_url
        async with traced_step(
            7,
            "open TryPallet portal and verify session",
            extra={"requested_url": safe_url(target_url, secrets)},
        ) as step:
            t0 = time.monotonic()
            resp = await safe_goto(session, target_url)
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            final_url = safe_url(session.current_url() or "", secrets)
            status_code = getattr(resp, "status", None) if resp else 200
            step.set_info(
                requested_url=safe_url(target_url, secrets),
                final_url=final_url,
                http_status=status_code,
                elapsed_ms=elapsed_ms,
            )

            block_markers = list(self.definition.block_markers) or None
            if await session.looks_blocked(block_markers):
                raise ChallengeError("TryPallet challenge detected after navigation")

            on_login = await is_login_page(session)
            user: dict[str, Any] | None = None
            if not on_login:
                user = await probe_session(session, self.definition.graphql_url)

            if user is not None:
                self._authenticated_user = user
                self._resolved_company_uuid = resolve_company_uuid(user, self.definition)
                log(
                    logger,
                    logging.INFO,
                    "TryPallet cached session reused",
                    carrier=self.code,
                    company_uuid=self.company_uuid,
                )
            else:
                log(
                    logger,
                    logging.INFO,
                    "TryPallet session requires authentication",
                    carrier=self.code,
                    login_page_detected=on_login,
                )
                await self._ensure_authenticated(session, force_login=True)

        if self.definition.landing_settle_s > 0:
            await asyncio.sleep(self.definition.landing_settle_s)

    async def graphql_request(
        self,
        session: BrowserSession,
        query: str,
        variables: Mapping[str, Any] | None = None,
        *,
        operation_name: str | None = None,
    ) -> dict[str, Any]:
        """Run a TryPallet GraphQL query with one-shot re-auth + retry on UNAUTHENTICATED."""
        status, payload = await post_graphql(
            session,
            self.definition.graphql_url,
            query,
            variables,
            operation_name=operation_name,
        )

        if status in (401, 403) or is_unauthenticated_response(payload):
            log(
                logger,
                logging.WARNING,
                "TryPallet GraphQL session expired; re-authenticating once",
                carrier=self.code,
                operation=operation_name or "graphql",
                http_status=status,
            )
            await self._ensure_authenticated(session, force_login=True)
            status, payload = await post_graphql(
                session,
                self.definition.graphql_url,
                query,
                variables,
                operation_name=operation_name,
            )
            if status in (401, 403) or is_unauthenticated_response(payload):
                raise ChallengeError(
                    f"TryPallet GraphQL remained UNAUTHENTICATED after re-auth "
                    f"({operation_name or 'query'})"
                )

        unwrapped = unwrap_graphql_payload(payload)
        if status >= 400 or unwrapped is None:
            raise RuntimeError(
                f"TryPallet GraphQL HTTP {status} error ({operation_name or 'query'})"
            )

        errors = graphql_error_messages(unwrapped)
        if errors and not unwrapped.get("data"):
            raise RuntimeError(
                f"TryPallet GraphQL error ({operation_name or 'query'}): {'; '.join(errors)}"
            )
        if errors:
            log(
                logger,
                logging.WARNING,
                "TryPallet GraphQL partial errors",
                carrier=self.code,
                operation=operation_name or "graphql",
                errors="; ".join(errors),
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
    ) -> list[dict[str, Any]]:
        """Fetch TryPallet customer portal order edges across Relay pages with UUID deduplication."""
        effective_company = company_uuid or self.company_uuid
        effective_page_size = max(1, int(page_size if page_size is not None else self.definition.page_size))
        effective_max_pages = max(1, int(max_pages if max_pages is not None else self.definition.max_pages))

        collected: list[dict[str, Any]] = []
        seen_order_uuids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None

        for _page_num in range(effective_max_pages):
            variables: dict[str, Any] = {
                "companyFilter": effective_company,
                "searchText": "" if search_text is None else str(search_text),
                "first": effective_page_size,
                "after": cursor,
                "totalCount": True,
            }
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
    ) -> dict[str, Any] | None:
        """Fetch full StandardOrderEntity detail (including nested orderEvents)."""
        resp = await self.graphql_request(
            session,
            ORDER_DETAIL_QUERY,
            {"uuid": order_uuid},
            operation_name=ORDER_DETAIL_OPERATION_NAME,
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
        except Exception as exc:
            log(
                logger,
                logging.DEBUG,
                "TryPallet optional ETA query skipped after error",
                carrier=self.code,
                shipment_uuid=shipment_uuid,
                error=f"{type(exc).__name__}: {exc}",
            )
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
        except Exception as exc:
            log(
                logger,
                logging.DEBUG,
                "TryPallet optional documents query skipped after error",
                carrier=self.code,
                shipment_uuid=shipment_uuid,
                error=f"{type(exc).__name__}: {exc}",
            )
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
        """Return ordered, deduplicated search terms for a tracking job.

        Carriers with custom reference formats can override this hook.
        """
        candidates: list[str] = []
        seen: set[str] = set()

        def _add(value: str | None) -> None:
            cleaned = str(value or "").strip()
            if not cleaned:
                return
            key = cleaned.casefold()
            if key not in seen:
                seen.add(key)
                candidates.append(cleaned)

        raw = str(job.search_value or "").strip()
        _add(raw)
        if self.definition.station_prefix_strip and raw:
            _add(normalize_reference(raw, strip_station_prefix=True))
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

        for idx, job in enumerate(chunk):
            if idx > 0 and self.effective_inter_pro_delay_s > 0:
                await asyncio.sleep(self.effective_inter_pro_delay_s)

            matched_node: dict[str, Any] | None = None
            candidates = self.build_search_candidates(job)
            for candidate in candidates:
                edges = await self.fetch_orders_paginated(
                    session,
                    search_text=candidate,
                )
                matched_node = select_matching_order(
                    edges,
                    job.search_value,
                    strip_station_prefix=self.definition.station_prefix_strip,
                )
                if matched_node is None and candidate.casefold() != job.search_value.strip().casefold():
                    matched_node = select_matching_order(
                        edges,
                        candidate,
                        strip_station_prefix=self.definition.station_prefix_strip,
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
                    await self.fetch_order_detail(session, order_uuid)
                    if order_uuid
                    else None
                )
                if order_detail is None:
                    log(
                        logger,
                        logging.WARNING,
                        "TryPallet order detail returned empty; falling back to listing node",
                        carrier=self.code,
                        order_uuid=order_uuid,
                        reference=job.search_value,
                    )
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

    def parse_order_response(
        self,
        order_data: dict[str, Any],
        job: TrackingJob,
        *,
        eta_data: dict[str, Any] | None = None,
        documents: list[dict[str, Any]] | None = None,
    ) -> TrackingResult:
        """Map a TryPallet order detail payload to ``TrackingResult``."""
        return parse_trypallet_order(
            order_data,
            reference=job.search_value,
            carrier_code=self.code,
            bill_to=str(job.carrier.bill_to or ""),
            ref_type="PRO",
            default_timezone=self.definition.default_timezone,
            order_status_map=self.definition.order_status_map or None,
            detailed_status_map=self.definition.detailed_status_map or None,
            eta_data=eta_data,
            documents=documents,
        )

    def parse_response(self, raw: Any, job: TrackingJob) -> TrackingResult:
        """Parse a captured TryPallet raw envelope (or empty not-found value)."""
        if raw is None or raw == [] or raw == {}:
            return TrackingResult(
                reference=job.search_value,
                ref_type="PRO",
                carrier_code=self.code,
                bill_to=str(job.carrier.bill_to or ""),
                status="UNKNOWN",
                delivered=False,
                events=[],
                raw={"order": None, "not_found": True},
            )

        if isinstance(raw, list) and raw and isinstance(raw[0], Mapping):
            return self.parse_response(dict(raw[0]), job)

        if isinstance(raw, Mapping):
            if "order" in raw:
                order_data = raw.get("order")
                if not isinstance(order_data, Mapping) or not order_data:
                    return TrackingResult(
                        reference=job.search_value,
                        ref_type="PRO",
                        carrier_code=self.code,
                        bill_to=str(job.carrier.bill_to or ""),
                        status="UNKNOWN",
                        delivered=False,
                        events=[],
                        raw={"order": None, "not_found": True},
                    )
                eta_raw = raw.get("eta")
                docs_raw = raw.get("documents")
                return self.parse_order_response(
                    dict(order_data),
                    job,
                    eta_data=dict(eta_raw) if isinstance(eta_raw, Mapping) else None,
                    documents=list(docs_raw) if isinstance(docs_raw, list) else None,
                )
            return self.parse_order_response(dict(raw), job)

        return TrackingResult(
            reference=job.search_value,
            ref_type="PRO",
            carrier_code=self.code,
            bill_to=str(job.carrier.bill_to or ""),
            status="UNKNOWN",
            delivered=False,
            events=[],
            raw={"order": None, "not_found": True},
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
