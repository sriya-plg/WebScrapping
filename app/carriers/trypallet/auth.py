"""TryPallet credential resolution, session probing, and portal login helpers."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from weakref import WeakKeyDictionary

from app.carriers.trypallet.config import (
    DEFAULT_TRYPALLET_BLOCK_MARKERS,
    DEFAULT_TRYPALLET_GRAPHQL_URL,
    DEFAULT_TRYPALLET_PORTAL_URL,
    TryPalletCarrierDefinition,
)
from app.carriers.trypallet.graphql import (
    ME_OPERATION_NAME,
    ME_QUERY,
    TRYPALLET_GRAPHQL_HEADERS,
    build_graphql_payload,
    extract_graphql_data,
    is_unauthenticated_response,
)
from app.core.exceptions import ChallengeError
from app.logging_setup import log, register_secret
from app.models import CarrierConfig

logger = logging.getLogger(__name__)

EMAIL_SELECTOR = "#email"
PASSWORD_SELECTOR = "#password"
SUBMIT_SELECTOR = 'button[type="submit"]'

CHALLENGE_MARKERS: tuple[str, ...] = (
    "captcha",
    "hcaptcha",
    "recaptcha",
    "turnstile",
    "verify you are human",
    "just a moment",
    "attention required",
    "two-factor",
    "2fa",
    "multi-factor",
    "mfa",
    "verification code",
    "authenticator",
    "one-time code",
)

_CHALLENGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (marker, re.compile(rf"\b{re.escape(marker)}\b", re.IGNORECASE))
    for marker in CHALLENGE_MARKERS
)

INVALID_CREDENTIAL_MARKERS: tuple[str, ...] = (
    "invalid email or password",
    "invalid credentials",
    "incorrect password",
    "incorrect email",
    "invalid username or password",
    "wrong password",
    "authentication failed",
    "account locked",
    "too many attempts",
)

_LOOP_LOGIN_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
_FALLBACK_LOGIN_LOCK: asyncio.Lock | None = None


@dataclass(frozen=True)
class TryPalletCredentials:
    """Resolved TryPallet credentials with safe repr that never exposes secrets."""

    username: str
    password: str
    source: str = "unknown"

    def __repr__(self) -> str:
        return (
            f"TryPalletCredentials(username={self.username!r}, "
            f"password='***', source={self.source!r})"
        )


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


def _sanitize_env_code(carrier_code: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", str(carrier_code or "").strip()).strip("_").upper()


def _parse_dotenv_file(path: Path) -> dict[str, str]:
    """Read key=value pairs from a ``.env`` file without mutating ``os.environ``."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = raw_val.strip()
        if val and val[0] in ("'", '"'):
            quote = val[0]
            end_idx = val.find(quote, 1)
            if end_idx != -1:
                val = val[1:end_idx]
            else:
                val = val[1:]
        else:
            # Strip inline comments preceded by whitespace on unquoted values.
            comment_idx = val.find(" #")
            if comment_idx != -1:
                val = val[:comment_idx].rstrip()
        values[key] = val
    return values


def _default_dotenv_paths() -> list[Path]:
    paths: list[Path] = []
    cwd_env = Path.cwd() / ".env"
    paths.append(cwd_env)
    try:
        repo_env = Path(__file__).resolve().parents[3] / ".env"
        if repo_env != cwd_env:
            paths.append(repo_env)
    except IndexError:
        pass
    return paths


def _extract_pair(mapping: Mapping[str, str], user_key: str, pass_key: str) -> tuple[str, str] | None:
    username = str(mapping.get(user_key) or "").strip()
    password = str(mapping.get(pass_key) or "").strip()
    if username and password:
        return username, password
    return None


def resolve_credentials(
    runtime_config: CarrierConfig | None,
    carrier_code: str,
    *,
    env: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
) -> TryPalletCredentials | None:
    """Resolve TryPallet credentials without hardcoding secrets.

    Precedence:
    1. ``runtime_config.user_name`` & ``runtime_config.password``
    2. ``TRYPALLET_<CODE>_USERNAME`` / ``TRYPALLET_<CODE>_PASSWORD`` from environment
    3. ``TRYPALLET_USERNAME`` / ``TRYPALLET_PASSWORD`` from environment
    4. Lightweight stdlib ``.env`` file fallback (never mutates ``os.environ``)

    Always registers any resolved password with ``app.logging_setup.register_secret``.
    """
    # 1. Runtime carrier config (from backend)
    if runtime_config is not None:
        cfg_user = str(runtime_config.user_name or "").strip()
        cfg_pass = (
            runtime_config.password.get_secret_value().strip()
            if runtime_config.password is not None
            else ""
        )
        if cfg_user and cfg_pass:
            register_secret(cfg_pass)
            return TryPalletCredentials(
                username=cfg_user,
                password=cfg_pass,
                source="runtime_config",
            )

    env_map: Mapping[str, str] = os.environ if env is None else env
    norm_code = _sanitize_env_code(carrier_code)
    scoped_user_key = f"TRYPALLET_{norm_code}_USERNAME" if norm_code else ""
    scoped_pass_key = f"TRYPALLET_{norm_code}_PASSWORD" if norm_code else ""

    # 2. Carrier-specific environment variables
    if scoped_user_key and scoped_pass_key:
        pair = _extract_pair(env_map, scoped_user_key, scoped_pass_key)
        if pair:
            register_secret(pair[1])
            return TryPalletCredentials(
                username=pair[0],
                password=pair[1],
                source=f"env:{scoped_user_key}",
            )

    # 3. Shared TryPallet environment variables
    pair = _extract_pair(env_map, "TRYPALLET_USERNAME", "TRYPALLET_PASSWORD")
    if pair:
        register_secret(pair[1])
        return TryPalletCredentials(
            username=pair[0],
            password=pair[1],
            source="env:TRYPALLET_USERNAME",
        )

    # 4. Lightweight stdlib .env fallback (read-only; never mutates os.environ)
    candidate_paths = [Path(env_file)] if env_file is not None else _default_dotenv_paths()
    for path in candidate_paths:
        dotenv_values = _parse_dotenv_file(path)
        if not dotenv_values:
            continue
        if scoped_user_key and scoped_pass_key:
            pair = _extract_pair(dotenv_values, scoped_user_key, scoped_pass_key)
            if pair:
                register_secret(pair[1])
                return TryPalletCredentials(
                    username=pair[0],
                    password=pair[1],
                    source=f"dotenv:{scoped_user_key}",
                )
        pair = _extract_pair(dotenv_values, "TRYPALLET_USERNAME", "TRYPALLET_PASSWORD")
        if pair:
            register_secret(pair[1])
            return TryPalletCredentials(
                username=pair[0],
                password=pair[1],
                source="dotenv:TRYPALLET_USERNAME",
            )

    return None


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

    # Optional test-double hook on mock sessions
    custom_post = getattr(session, "post_graphql", None)
    if callable(custom_post):
        raw_resp = await _maybe_await(custom_post(graphql_url, payload, headers=headers))
        if isinstance(raw_resp, tuple) and len(raw_resp) == 2:
            return int(raw_resp[0]), raw_resp[1]
        return 200, raw_resp

    # Primary path: Playwright BrowserContext.request.post (automatically shares cookies)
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

    # Fallback: in-page fetch with credentials: "include"
    page = getattr(session, "page", None)
    eval_fn = getattr(page, "evaluate", None) if page is not None else None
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

    raise RuntimeError("TryPallet session does not expose context.request.post or page.evaluate")


async def probe_session(
    session: Any,
    graphql_url: str = DEFAULT_TRYPALLET_GRAPHQL_URL,
) -> dict[str, Any] | None:
    """Verify whether the browser session holds an active TryPallet ``appSession``.

    Returns the ``meAsThirdPartyUser`` payload dict if authenticated, or ``None`` if
    unauthenticated or expired.
    """
    try:
        status, payload = await post_graphql(
            session,
            graphql_url,
            ME_QUERY,
            operation_name=ME_OPERATION_NAME,
        )
    except Exception as exc:
        logger.debug("TryPallet session probe failed: %s", exc)
        return None

    if status in (401, 403) or status >= 500:
        return None
    if is_unauthenticated_response(payload):
        return None

    user = extract_graphql_data(payload, "meAsThirdPartyUser")
    if isinstance(user, Mapping) and user.get("uuid"):
        return dict(user)
    return None


async def _selector_visible(page: Any, selector: str) -> bool | None:
    """Return True/False if visibility could be checked, or None if unavailable."""
    if page is None:
        return None
    locator_fn = getattr(page, "locator", None)
    if callable(locator_fn):
        try:
            loc = locator_fn(selector)
            first = getattr(loc, "first", loc)
            is_visible = getattr(first, "is_visible", None)
            if callable(is_visible):
                return bool(await _maybe_await(is_visible()))
            count_fn = getattr(loc, "count", None)
            if callable(count_fn):
                return int(await _maybe_await(count_fn())) > 0
        except Exception:
            return False
    query_selector = getattr(page, "query_selector", None)
    if callable(query_selector):
        try:
            elem = await _maybe_await(query_selector(selector))
            return elem is not None
        except Exception:
            return False
    return None


async def is_login_page(session: Any) -> bool:
    """Return True when the current browser page is the TryPallet login screen."""
    page = getattr(session, "page", None)
    email_vis = await _selector_visible(page, EMAIL_SELECTOR)
    pass_vis = await _selector_visible(page, PASSWORD_SELECTOR)
    if email_vis and pass_vis:
        return True

    current_url = ""
    current_url_fn = getattr(session, "current_url", None)
    if callable(current_url_fn):
        try:
            current_url = str(current_url_fn() or "")
        except Exception:
            current_url = ""
    if not current_url:
        return False

    parsed = urlparse(current_url)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "/").rstrip("/") or "/"
    if "trypallet.com" not in host:
        return False
    if path.startswith("/customer-portal"):
        return False
    return path in {"/", "/login", "/sign-in", "/signin"}


def resolve_company_uuid(
    user_payload: Mapping[str, Any] | None,
    definition: TryPalletCarrierDefinition,
) -> str:
    """Confirm ``definition.company_uuid`` against ``meAsThirdPartyUser`` contacts.

    Falls back defensively by SCAC, stripped company name, or stripped company name
    prefix (handling quirks such as Baton Rouge Cargo's trailing space).
    """
    contacts = user_payload.get("contacts") if isinstance(user_payload, Mapping) else None
    if not isinstance(contacts, list) or not contacts:
        return definition.company_uuid

    companies: list[Mapping[str, Any]] = []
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

    if not companies:
        return definition.company_uuid

    # 1. Exact UUID match
    target_uuid = definition.company_uuid.strip()
    for company in companies:
        if str(company.get("uuid") or "").strip() == target_uuid:
            return target_uuid

    # 2. SCAC match (primary or alternate)
    target_scac = definition.scac.strip().upper()
    if target_scac:
        for company in companies:
            primary_scac = str(company.get("standardCarrierAlphaCode") or "").strip().upper()
            alt_scac = str(company.get("alternateStandardCarrierAlphaCode") or "").strip().upper()
            if target_scac in {primary_scac, alt_scac}:
                matched_uuid = str(company["uuid"]).strip()
                log(
                    logger,
                    logging.INFO,
                    "TryPallet company UUID resolved via SCAC fallback",
                    carrier=definition.code,
                    scac=target_scac,
                    resolved_uuid=matched_uuid,
                )
                return matched_uuid

    # 3. Stripped exact company name match
    target_name = definition.company_name.strip().casefold()
    if target_name:
        for company in companies:
            cname = str(company.get("name") or "").strip().casefold()
            if cname and cname == target_name:
                matched_uuid = str(company["uuid"]).strip()
                log(
                    logger,
                    logging.INFO,
                    "TryPallet company UUID resolved via company name fallback",
                    carrier=definition.code,
                    resolved_uuid=matched_uuid,
                )
                return matched_uuid

    # 4. Stripped company name prefix match
    target_prefix = definition.company_name_prefix.strip().casefold()
    if target_prefix:
        for company in companies:
            cname = str(company.get("name") or "").strip().casefold()
            if cname and cname.startswith(target_prefix):
                matched_uuid = str(company["uuid"]).strip()
                log(
                    logger,
                    logging.INFO,
                    "TryPallet company UUID resolved via prefix fallback",
                    carrier=definition.code,
                    resolved_uuid=matched_uuid,
                )
                return matched_uuid

    log(
        logger,
        logging.WARNING,
        "TryPallet company UUID not found in meAsThirdPartyUser contacts; using configured UUID",
        carrier=definition.code,
        configured_uuid=definition.company_uuid,
    )
    return definition.company_uuid


async def _read_body_text(session: Any) -> str:
    page = getattr(session, "page", None)
    if page is None:
        return ""
    inner_text = getattr(page, "inner_text", None)
    if callable(inner_text):
        try:
            return str(await _maybe_await(inner_text("body")) or "")[:4000]
        except Exception:
            return ""
    return ""


def _is_customer_portal_url(url: str | None) -> bool:
    if not url:
        return False
    parsed = urlparse(str(url))
    path = (parsed.path or "").strip().lower()
    return path.startswith("/customer-portal")


def detect_challenge_marker(
    body_text: str | None,
    *,
    current_url: str | None = None,
) -> str | None:
    """Return a matched CAPTCHA/MFA challenge marker on auth pages, or ``None``.

    Skips body-text challenge scanning once redirected into ``/customer-portal`` and
    uses word-boundary matching so short tokens (e.g. ``mfa``, ``2fa``) cannot
    false-trigger on order references or normal portal grid text.
    """
    if _is_customer_portal_url(current_url):
        return None
    text = str(body_text or "")
    if not text:
        return None
    for marker, pattern in _CHALLENGE_PATTERNS:
        if pattern.search(text):
            return marker
    return None


async def _assert_not_challenged(
    session: Any,
    block_markers: Sequence[str] | None = None,
) -> None:
    current_url = ""
    current_url_fn = getattr(session, "current_url", None)
    if callable(current_url_fn):
        try:
            current_url = str(current_url_fn() or "")
        except Exception:
            current_url = ""

    markers = list(block_markers or DEFAULT_TRYPALLET_BLOCK_MARKERS)
    looks_blocked = getattr(session, "looks_blocked", None)
    if callable(looks_blocked):
        try:
            if await _maybe_await(looks_blocked(markers)):
                raise ChallengeError("TryPallet challenge or anti-bot gate detected")
        except ChallengeError:
            raise
        except Exception:
            pass

    if _is_customer_portal_url(current_url):
        return

    body_text = await _read_body_text(session)
    matched = detect_challenge_marker(body_text, current_url=current_url)
    if matched is not None:
        raise ChallengeError(f"TryPallet CAPTCHA/MFA challenge detected ({matched})")


async def _fill_input(page: Any, selector: str, value: str) -> None:
    fill_fn = getattr(page, "fill", None)
    if callable(fill_fn):
        await _maybe_await(fill_fn(selector, value))
        return
    locator_fn = getattr(page, "locator", None)
    if callable(locator_fn):
        loc = locator_fn(selector)
        first = getattr(loc, "first", loc)
        await _maybe_await(first.fill(value))
        return
    raise RuntimeError(f"Unable to fill TryPallet login field {selector}")


async def _click_selector(page: Any, selector: str) -> None:
    click_fn = getattr(page, "click", None)
    if callable(click_fn):
        await _maybe_await(click_fn(selector))
        return
    locator_fn = getattr(page, "locator", None)
    if callable(locator_fn):
        loc = locator_fn(selector)
        first = getattr(loc, "first", loc)
        await _maybe_await(first.click())
        return
    raise RuntimeError(f"Unable to click TryPallet login selector {selector}")


_NAVIGATION_ABORT_MARKERS: tuple[str, ...] = (
    "err_aborted",
    "interrupted by another navigation",
    "navigation interrupted",
)


def _is_navigation_abort_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _NAVIGATION_ABORT_MARKERS)


async def safe_goto(session: Any, url: str, *, settle_s: float = 0.3) -> Any:
    """Navigate with tolerance for TryPallet SPA redirect races (``net::ERR_ABORTED``).

    When an expired ``appSession`` causes TryPallet's React SPA to redirect the tab to
    ``/`` concurrently with ``session.goto(...)``, Chromium aborts the explicit goto
    with ``net::ERR_ABORTED`` or ``interrupted by another navigation``. Wait for the
    competing navigation to settle; if already on the login screen (or already on the
    intended portal path), continue cleanly, otherwise retry ``session.goto(url)`` once.
    """
    try:
        return await _maybe_await(session.goto(url))
    except Exception as exc:
        if not _is_navigation_abort_error(exc):
            raise
        log(
            logger,
            logging.INFO,
            "TryPallet navigation aborted by concurrent SPA redirect; settling",
            target_url=url,
            error=str(exc)[:200],
        )
        page = getattr(session, "page", None)
        wait_for_load_state = (
            getattr(page, "wait_for_load_state", None) if page is not None else None
        )
        if callable(wait_for_load_state):
            try:
                await _maybe_await(wait_for_load_state("domcontentloaded", timeout=5_000))
            except Exception:
                pass
        if settle_s > 0:
            await asyncio.sleep(settle_s)

        if await is_login_page(session):
            return None

        current_url = ""
        current_url_fn = getattr(session, "current_url", None)
        if callable(current_url_fn):
            try:
                current_url = str(current_url_fn() or "")
            except Exception:
                current_url = ""

        target_host = (urlparse(url).hostname or "").lower()
        current_host = (urlparse(current_url).hostname or "").lower()
        if (
            target_host
            and current_host == target_host
            and _is_customer_portal_url(url)
            and _is_customer_portal_url(current_url)
        ):
            return None

        try:
            return await _maybe_await(session.goto(url))
        except Exception as retry_exc:
            if _is_navigation_abort_error(retry_exc) and await is_login_page(session):
                return None
            raise


async def _login_trypallet_unlocked(
    session: Any,
    *,
    portal_url: str = DEFAULT_TRYPALLET_PORTAL_URL,
    graphql_url: str = DEFAULT_TRYPALLET_GRAPHQL_URL,
    username: str | None,
    password: str | None,
    block_markers: Sequence[str] | None = None,
    post_login_timeout_s: float = 20.0,
    poll_interval_s: float = 0.25,
) -> dict[str, Any]:
    """Perform TryPallet portal login assuming caller holds the portal login lock."""
    clean_user = str(username or "").strip()
    clean_pass = str(password or "").strip()
    if not clean_user or not clean_pass:
        raise ChallengeError("TryPallet login requires both username and password")

    register_secret(clean_pass)

    log(
        logger,
        logging.INFO,
        "TryPallet login starting",
        portal_url=portal_url,
    )
    await safe_goto(session, portal_url)
    await _assert_not_challenged(session, block_markers)

    # Cached session may already have redirected into the customer portal on navigation.
    if not await is_login_page(session):
        existing_user = await probe_session(session, graphql_url)
        if existing_user is not None:
            await _maybe_await(session.save_state())
            return existing_user

    page = getattr(session, "page", None)
    if page is None:
        raise ChallengeError("TryPallet login requires an active browser page")

    wait_for_selector = getattr(page, "wait_for_selector", None)
    if callable(wait_for_selector):
        try:
            await _maybe_await(wait_for_selector(EMAIL_SELECTOR, timeout=10_000))
        except Exception as exc:
            await _assert_not_challenged(session, block_markers)
            raise ChallengeError(f"TryPallet login email input not available: {exc}") from exc

    await _fill_input(page, EMAIL_SELECTOR, clean_user)
    await _fill_input(page, PASSWORD_SELECTOR, clean_pass)
    await _click_selector(page, SUBMIT_SELECTOR)

    deadline = time.monotonic() + max(post_login_timeout_s, 0.1)
    while True:
        await _assert_not_challenged(session, block_markers)

        user = await probe_session(session, graphql_url)
        if user is not None:
            await _maybe_await(session.save_state())
            log(
                logger,
                logging.INFO,
                "TryPallet login succeeded",
                user_uuid=str(user.get("uuid") or ""),
            )
            return user

        body_text = (await _read_body_text(session)).lower()
        for marker in INVALID_CREDENTIAL_MARKERS:
            if marker in body_text:
                raise ChallengeError(f"TryPallet login rejected ({marker})")

        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(poll_interval_s)

    await _assert_not_challenged(session, block_markers)
    raise ChallengeError("TryPallet login failed to establish an authenticated session")


async def login_trypallet(
    session: Any,
    *,
    portal_url: str = DEFAULT_TRYPALLET_PORTAL_URL,
    graphql_url: str = DEFAULT_TRYPALLET_GRAPHQL_URL,
    username: str | None,
    password: str | None,
    block_markers: Sequence[str] | None = None,
    post_login_timeout_s: float = 20.0,
    poll_interval_s: float = 0.25,
) -> dict[str, Any]:
    """Authenticate a Playwright browser session with TryPallet under a shared lock.

    Navigates to ``portal_url``, checks for CAPTCHA/MFA blocks, submits credentials,
    verifies ``meAsThirdPartyUser``, persists browser state via ``session.save_state()``,
    and returns the authenticated user dict. Raises ``ChallengeError`` on missing
    credentials, invalid login, CAPTCHA/MFA, or persistent auth failure.
    """
    async with get_portal_login_lock():
        return await _login_trypallet_unlocked(
            session,
            portal_url=portal_url,
            graphql_url=graphql_url,
            username=username,
            password=password,
            block_markers=block_markers,
            post_login_timeout_s=post_login_timeout_s,
            poll_interval_s=poll_interval_s,
        )
