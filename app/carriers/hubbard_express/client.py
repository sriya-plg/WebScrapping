"""Async HTTP client for Hubbard Express Air Freight (e-Courier JSON API).

Verified endpoints on ``hubbardexpress.e-courier.com``:
  - ``POST .../ecJsonCustomerPortal.asmx/GuestSearchOrders``
  - ``POST .../ecJsonCustomerPortal.asmx/GetBrandingInfo``
  - ``POST .../ecJsonCustomerPortal.asmx/Login`` (authenticated flow)
  - ``POST .../ecJsonCustomerPortal.asmx/SearchOrders`` (authenticated flow)
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from app.carriers.hubbard_express.auth import (
    HubbardCredentials,
    HubbardSessionTokens,
    validate_order_number,
    validate_zip_code,
)
from app.carriers.hubbard_express.config import (
    DEFAULT_ECOURIER_API_BASE,
    DEFAULT_ECOURIER_PORTAL_ORIGIN,
    GET_JSON_ORDER_PATH,
    GUEST_SEARCH_ORDERS_PATH,
    HUBBARD_EXPRESS_CONFIG,
    HUBBARD_TENANT_ID,
    LOGIN_PATH,
    SEARCH_ORDERS_PATH,
    HubbardExpressConfig,
)
from app.carriers.hubbard_express.exceptions import (
    HubbardAuthError,
    HubbardChallengeError,
    HubbardExpressError,
    HubbardNetworkError,
    HubbardTimeoutError,
)
from app.logging_setup import register_secret

logger = logging.getLogger(__name__)

_CLOUDFLARE_HTML_RX = re.compile(
    r"just a moment|cf-turnstile|performing security verification|challenges\.cloudflare\.com",
    re.IGNORECASE,
)

_AUTH_ERROR_RX = re.compile(
    r"unauthori[sz]ed|session\s*(has\s*)?expired|invalid\s*(user|password|credentials|session|guid)"
    r"|login\s*required|authentication\s*required|not\s*logged\s*in",
    re.IGNORECASE,
)


def is_cloudflare_challenge(status_code: int, headers: dict[str, str], body_text: str) -> bool:
    """Detect Cloudflare Turnstile / managed challenge responses."""
    lower_headers = {k.lower(): str(v).lower() for k, v in headers.items()}
    if lower_headers.get("cf-mitigated") == "challenge":
        return True
    if status_code in (403, 503) and _CLOUDFLARE_HTML_RX.search(body_text or ""):
        return True
    return False


def is_auth_error_payload(payload: Any) -> str | None:
    """Return an error reason if an e-Courier JSON payload indicates auth/session failure."""
    if not isinstance(payload, dict):
        return None
    status = str(payload.get("Status") or "").strip()
    desc = str(payload.get("StatusDescription") or payload.get("Message") or "").strip()
    if status == "-99" and (not desc or _AUTH_ERROR_RX.search(desc)):
        return desc or "e-Courier authentication or session required (Status -99)"
    if desc and _AUTH_ERROR_RX.search(desc):
        return desc
    return None


def build_guest_search_payload(
    order_number: str,
    zip_code: str = "",
    *,
    page: int = 1,
    page_size: int = 10,
    filter_auth: bool = False,
) -> dict[str, Any]:
    """Build the exact JSON body expected by ``ecJsonCustomerPortal.asmx/GuestSearchOrders``."""
    return {
        "OrderNumber": order_number,
        "ZipCode": zip_code,
        "Page": page,
        "PageSize": page_size,
        "FilterAuth": filter_auth,
    }


def build_authenticated_search_payload(
    keyword: str,
    *,
    from_date: str | None = None,
    to_date: str | None = None,
    window_days: int = 180,
    page: int = 1,
    page_size: int = 10,
    show_completed: bool = True,
    is_order_number: bool = False,
    status_filter: str = "",
) -> dict[str, Any]:
    """Build the exact JSON body expected by ``ecJsonCustomerPortal.asmx/SearchOrders``.

    Uses ``MM/DD/YYYY`` date strings matching the live e-Courier portal contract and
    searches by ``Keyword`` (which matches both Order# and HAWB# / ``OrderAuth``).
    """
    now = datetime.now(timezone.utc)
    resolved_to = to_date or now.strftime("%m/%d/%Y")
    resolved_from = from_date or (now - timedelta(days=max(1, window_days))).strftime("%m/%d/%Y")
    return {
        "Keyword": keyword,
        "FromDate": resolved_from,
        "ToDate": resolved_to,
        "Page": page,
        "PageSize": page_size,
        "ShowCompleted": show_completed,
        "IsOrderNumber": is_order_number,
        "StatusFilter": status_filter,
    }


class HubbardExpressClient:
    """Async httpx client for Hubbard Express e-Courier tracking endpoints."""

    def __init__(
        self,
        config: HubbardExpressConfig = HUBBARD_EXPRESS_CONFIG,
        *,
        api_base: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        session_tokens: HubbardSessionTokens | None = None,
    ) -> None:
        self.config = config
        self.api_base = (api_base or config.ecourier_api_base or DEFAULT_ECOURIER_API_BASE).rstrip("/")
        self._session_tokens = session_tokens
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=config.http_timeout_s,
            follow_redirects=True,
        )

    @property
    def session_tokens(self) -> HubbardSessionTokens | None:
        return self._session_tokens

    def set_session_tokens(self, tokens: HubbardSessionTokens | None) -> None:
        if tokens is not None and tokens.user_guid:
            register_secret(tokens.user_guid)
        self._session_tokens = tokens

    async def __aenter__(self) -> "HubbardExpressClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    def _endpoint_url(self, method_path: str) -> str:
        return f"{self.api_base}/{method_path.lstrip('/')}"

    def _base_headers(self, *, include_auth: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": (
                f"{(self.config.portal_origin or DEFAULT_ECOURIER_PORTAL_ORIGIN).rstrip('/')}"
                f"/guest-tracking?tenantId={self.config.tenant_id or HUBBARD_TENANT_ID}"
            ),
        }
        if include_auth and self._session_tokens is not None:
            headers.update(self._session_tokens.to_headers())
        return headers

    async def _post_json(
        self,
        method_path: str,
        payload: dict[str, Any],
        *,
        include_auth: bool = False,
    ) -> dict[str, Any]:
        url = self._endpoint_url(method_path)
        headers = self._base_headers(include_auth=include_auth)
        attempts = max(1, int(self.config.http_retries))

        for attempt in range(attempts):
            try:
                response = await self._http.post(url, json=payload, headers=headers)
            except httpx.TimeoutException as exc:
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(2**attempt, 4))
                    continue
                raise HubbardTimeoutError(
                    f"Hubbard Express API timed out calling {method_path}"
                ) from exc
            except httpx.NetworkError as exc:
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(2**attempt, 4))
                    continue
                raise HubbardNetworkError(
                    f"Hubbard Express network error calling {method_path}: {type(exc).__name__}"
                ) from exc

            body_text = response.text or ""
            resp_headers = dict(response.headers)

            if is_cloudflare_challenge(response.status_code, resp_headers, body_text):
                raise HubbardChallengeError(
                    "Cloudflare security verification blocked Hubbard Express API request "
                    "(run `python -m app.main assist HUBB` to seed browser session clearance)"
                )

            if response.status_code in (401, 403):
                raise HubbardAuthError(
                    f"Hubbard Express authentication required or rejected (HTTP {response.status_code})"
                )

            if response.status_code >= 500:
                if attempt + 1 < attempts:
                    await asyncio.sleep(min(2**attempt, 4))
                    continue
                raise HubbardExpressError(
                    f"Hubbard Express server error (HTTP {response.status_code})"
                )

            if response.is_error:
                raise HubbardExpressError(
                    f"Hubbard Express API error (HTTP {response.status_code})"
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise HubbardExpressError(
                    f"Hubbard Express {method_path} returned non-JSON response"
                ) from exc

            if not isinstance(data, dict):
                return {"Results": data if isinstance(data, list) else []}

            auth_reason = is_auth_error_payload(data)
            if auth_reason:
                raise HubbardAuthError(auth_reason)

            return data

        raise HubbardExpressError(f"Hubbard Express request to {method_path} failed")

    async def guest_search_order(
        self,
        order_number: str,
        zip_code: str | None = None,
        *,
        require_zip: bool | None = None,
        page: int = 1,
        page_size: int | None = None,
        filter_auth: bool | None = None,
    ) -> dict[str, Any]:
        """Search for an order via the public ``GuestSearchOrders`` endpoint.

        Enforces order-number and destination ZIP validation matching the portal's
        verified guest tracking requirements.
        """
        cleaned_order = validate_order_number(order_number)
        zip_required = (
            self.config.require_dest_zip_in_guest_mode
            if require_zip is None
            else require_zip
        )
        cleaned_zip = validate_zip_code(zip_code, required=zip_required)
        payload = build_guest_search_payload(
            cleaned_order,
            cleaned_zip,
            page=page,
            page_size=page_size or self.config.page_size,
            filter_auth=self.config.filter_auth if filter_auth is None else filter_auth,
        )
        return await self._post_json(GUEST_SEARCH_ORDERS_PATH, payload, include_auth=False)

    async def login(self, credentials: HubbardCredentials) -> HubbardSessionTokens:
        """Authenticate against e-Courier ``Login`` and store returned session tokens."""
        register_secret(credentials.password)
        data = await self._post_json(
            LOGIN_PATH,
            {
                "UserName": credentials.username,
                "Password": credentials.password,
            },
            include_auth=False,
        )
        user_guid = str(data.get("UserGUID") or data.get("userguid") or "").strip()
        customer_id = str(data.get("CustomerID") or data.get("customerid") or "").strip()
        if not user_guid:
            reason = str(data.get("StatusDescription") or "login did not return UserGUID")
            raise HubbardAuthError(f"Hubbard Express login failed: {reason}")
        tokens = HubbardSessionTokens(user_guid=user_guid, customer_id=customer_id)
        self.set_session_tokens(tokens)
        return tokens

    async def authenticated_search_order(
        self,
        order_number: str,
        *,
        credentials: HubbardCredentials | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        page: int = 1,
        page_size: int | None = None,
        show_completed: bool = True,
        is_order_number: bool = False,
        status_filter: str = "",
    ) -> dict[str, Any]:
        """Search for an order/HAWB using an authenticated e-Courier session.

        If the session is expired and ``credentials`` were supplied, re-authenticates
        once and retries the lookup.
        """
        cleaned_keyword = validate_order_number(order_number)
        if self._session_tokens is None:
            if credentials is None:
                raise HubbardAuthError(
                    "Hubbard Express authenticated search requires credentials or session tokens"
                )
            await self.login(credentials)

        payload = build_authenticated_search_payload(
            cleaned_keyword,
            from_date=from_date,
            to_date=to_date,
            window_days=self.config.search_window_days,
            page=page,
            page_size=page_size or self.config.page_size,
            show_completed=show_completed,
            is_order_number=is_order_number,
            status_filter=status_filter,
        )
        try:
            return await self._post_json(SEARCH_ORDERS_PATH, payload, include_auth=True)
        except HubbardAuthError:
            if credentials is None:
                raise
            logger.info("Hubbard Express session expired; re-authenticating once")
            self._session_tokens = None
            await self.login(credentials)
            return await self._post_json(SEARCH_ORDERS_PATH, payload, include_auth=True)

    async def get_json_order(
        self,
        order_id: str,
        *,
        credentials: HubbardCredentials | None = None,
    ) -> dict[str, Any]:
        """Fetch full order details (stops, job stops, POD, documents) via ``GetJsonOrder``."""
        cleaned_id = validate_order_number(order_id)
        if self._session_tokens is None:
            if credentials is None:
                raise HubbardAuthError(
                    "Hubbard Express GetJsonOrder requires credentials or session tokens"
                )
            await self.login(credentials)

        payload = {"OrderID": cleaned_id}
        try:
            return await self._post_json(GET_JSON_ORDER_PATH, payload, include_auth=True)
        except HubbardAuthError:
            if credentials is None:
                raise
            logger.info("Hubbard Express session expired on GetJsonOrder; re-authenticating once")
            self._session_tokens = None
            await self.login(credentials)
            return await self._post_json(GET_JSON_ORDER_PATH, payload, include_auth=True)
