"""Reusable opt-in browser interaction helpers shared by carrier scrapers."""
from __future__ import annotations

import asyncio
import logging
import random
import re
from pathlib import Path
from typing import Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.browser.base import BrowserSession
from app.browser.session_utils import DEFAULT_CONSENT_SELECTORS
from app.carriers.shared.parsing import pro_digits
from app.logging_setup import log

logger = logging.getLogger(__name__)


def safe_url(url: str, secrets: Sequence[str] = ()) -> str:
    """Redact sensitive query parameters and registered secret strings from a URL."""
    parts = urlsplit(url)
    query = [
        (
            key,
            "REDACTED"
            if re.search(r"password|token|auth|key|secret|cookie|credential|session", key, re.I)
            else value,
        )
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    cleaned = urlunsplit((parts.scheme, host, parts.path, urlencode(query), ""))
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "REDACTED")
    return cleaned


def response_url_without_query(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def safe_error(exc: Exception, secrets: Sequence[str] = ()) -> str:
    message = str(exc)
    for secret in secrets:
        if secret:
            message = message.replace(secret, "REDACTED")
    return message[:300]


async def human_delay(minimum: float, maximum: float) -> None:
    if maximum > 0:
        await asyncio.sleep(random.uniform(max(0.0, minimum), max(minimum, maximum)))


async def dismiss_consent(
    session: BrowserSession,
    selectors: Sequence[str] | None = None,
) -> None:
    for sel in selectors or DEFAULT_CONSENT_SELECTORS:
        try:
            if await session.is_visible(sel):
                await session.click(sel)
                log(logger, logging.INFO, "cookie banner dismissed", selector=sel)
                await asyncio.sleep(1)
                return
        except Exception:
            continue


async def resolve_tracking_controls(
    session: BrowserSession,
    input_candidates: Sequence[str],
    submit_selector: str,
) -> tuple[str, str]:
    """Wait for the first visible tracking input and submit button, with auto-discovery fallback."""
    input_sel = ""
    for candidate in input_candidates:
        if not candidate:
            continue
        if await session.wait_for_selector(candidate, timeout_s=12):
            input_sel = candidate
            break

    submit_sel = submit_selector
    if not input_sel:
        discovered = await session.discover_search_box()
        if discovered and discovered.get("input"):
            input_sel = discovered["input"]
            submit_sel = submit_selector or discovered.get("submit") or submit_sel
            log(
                logger,
                logging.INFO,
                "tracking controls auto-discovered",
                input_selector=input_sel,
                submit_selector=submit_sel,
            )
    if not input_sel:
        raise TimeoutError("tracking input was not available")

    if submit_sel and not await session.wait_for_selector(submit_sel, timeout_s=8):
        discovered = await session.discover_search_box()
        if discovered and discovered.get("submit"):
            submit_sel = discovered["submit"]
            log(logger, logging.INFO, "submit control auto-discovered", submit_selector=submit_sel)

    log(logger, logging.INFO, "tracking controls ready", input_selector=input_sel, submit_selector=submit_sel)
    return input_sel, submit_sel


async def fill_multiline_instant(
    session: BrowserSession,
    selector: str,
    pros: Sequence[str],
    delimiter: str = "\n",
) -> str:
    """Paste all PROs into an input/textarea immediately."""
    expected_text = delimiter.join(pros)
    setter = getattr(session, "set_input_value", None)
    if setter is not None:
        await setter(selector, expected_text)
    else:
        await session.fill(selector, expected_text, human=False)
    return expected_text


async def fill_gradual(
    session: BrowserSession,
    selector: str,
    pros: Sequence[str],
    *,
    delimiter: str = "\n",
    typing_delay_ms: float = 0.0,
    inter_pro_delay_s: float = 0.0,
) -> str:
    """Type PRO numbers gradually with per-character and inter-PRO delays."""
    expected_text = delimiter.join(pros)
    await session.type_text(selector, "", clear=True)
    for index, pro in enumerate(pros):
        if index > 0:
            await session.type_text(selector, delimiter, delay_ms=0, clear=False)
            if inter_pro_delay_s > 0:
                await asyncio.sleep(inter_pro_delay_s)
        await session.type_text(selector, pro, delay_ms=typing_delay_ms, clear=False)
    return expected_text


async def fill_tag_input(
    session: BrowserSession,
    selector: str,
    pros: Sequence[str],
    *,
    inter_pro_delay_s: float = 0.0,
) -> str:
    """Enter PRO numbers into a chip/tag input (fill + Enter per PRO)."""
    for index, pro in enumerate(pros):
        await session.fill(selector, pro, human=False)
        await session.press(selector, "Enter")
        if index + 1 < len(pros) and inter_pro_delay_s > 0:
            await asyncio.sleep(inter_pro_delay_s)
    return ",".join(pros)


def _tracking_lines(text: str) -> list[str]:
    return [line.strip() for line in text.replace("\r\n", "\n").split("\n") if line.strip()]


def _normalize_tracking_text(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


async def verify_tracking_input(
    session: BrowserSession,
    selector: str,
    expected_text: str,
) -> None:
    """Confirm multiline PRO numbers were not merged or truncated in the textarea."""
    actual_val = await session.get_value(selector)
    expected_clean = _normalize_tracking_text(expected_text)
    actual_clean = _normalize_tracking_text(actual_val or "")
    if actual_clean == expected_clean:
        log(logger, logging.INFO, "tracking input verified", line_count=len(_tracking_lines(actual_clean)), mode="exact")
        return

    expected_lines = _tracking_lines(expected_clean)
    actual_lines = _tracking_lines(actual_clean)
    log(
        logger,
        logging.WARNING,
        "tracking input mismatch after entry",
        expected_lines=expected_lines,
        actual_lines=actual_lines,
        expected_line_count=len(expected_lines),
        actual_line_count=len(actual_lines),
    )

    setter = getattr(session, "set_input_value", None)
    if setter is not None:
        await setter(selector, expected_text)
        actual_val = await session.get_value(selector)
        actual_clean = _normalize_tracking_text(actual_val or "")
        if actual_clean == expected_clean:
            log(
                logger,
                logging.INFO,
                "tracking input corrected via set_input_value",
                line_count=len(_tracking_lines(actual_clean)),
            )
            return

    merged = [line for line in actual_lines if len(pro_digits(line)) > 12]
    if merged or (len(actual_lines) < len(expected_lines) and len(actual_lines) <= 2):
        raise ValueError(
            "PRO numbers were merged or truncated in the tracking box "
            f"(expected {len(expected_lines)} lines, got {len(actual_lines)}; merged={merged[:2]})"
        )
    if len(actual_lines) == 1 and len(expected_lines) > 1:
        raise ValueError(
            "PRO numbers were merged onto one line; multiline entry failed "
            f"(expected {len(expected_lines)} lines, got 1)"
        )


async def wait_before_submit(
    session: BrowserSession,
    submit_selector: str,
    *,
    response_timeout_s: float,
    pre_submit_delay_s: float,
    action_min_delay_s: float,
    action_max_delay_s: float,
) -> None:
    """Wait until the submit button is enabled and apply pre-submit pacing."""
    wait_ready = getattr(session, "wait_ready", None)
    if wait_ready is not None and submit_selector:
        try:
            await wait_ready(submit_selector, timeout_s=min(20.0, response_timeout_s))
        except Exception as exc:
            logger.warning("submit control not ready before click: %s", type(exc).__name__)
    if pre_submit_delay_s > 0:
        await asyncio.sleep(pre_submit_delay_s)
    else:
        await human_delay(action_min_delay_s, action_max_delay_s)


async def return_to_url(
    session: BrowserSession,
    target_url: str | None,
    *,
    consent_selectors: Sequence[str] | None = None,
    settle_s: float = 1.0,
) -> None:
    """Navigate back to the carrier's tracking URL between chunks if the site navigated away."""
    if not target_url:
        return
    try:
        current = (session.current_url() or "").split("?")[0].rstrip("/")
        target = target_url.split("?")[0].rstrip("/")
        if current != target:
            await session.goto(target_url)
            await dismiss_consent(session, consent_selectors)
            if settle_s > 0:
                await asyncio.sleep(settle_s)
    except Exception as exc:
        logger.warning("return to tracking page failed: %s", type(exc).__name__)


async def check_not_found_markers(session: BrowserSession, markers: Sequence[str]) -> str | None:
    """Return the first not-found banner text visible in document.body."""
    for marker in markers:
        try:
            found = await session.evaluate(
                f"() => document.body && document.body.innerText.toLowerCase().includes({marker.lower()!r})"
            )
        except Exception:
            found = False
        if found:
            return marker
    return None


async def save_diagnostic(
    session: BrowserSession,
    debug_dir: Path,
    client: str,
    code: str,
    stage: str,
    index: int,
    secrets: Sequence[str] = (),
) -> None:
    """Capture a screenshot + sanitized URL file into debug_dir."""
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", f"{client}_{code}_{stage}_{index}")
    screenshot = debug_dir / f"{name}.png"
    url_file = debug_dir / f"{name}.url"
    try:
        path = await session.save_debug(str(screenshot))
        url_file.parent.mkdir(parents=True, exist_ok=True)
        url_file.write_text(safe_url(session.current_url(), secrets), encoding="utf-8")
        logger.warning(
            "scrape diagnostic saved",
            extra={
                "fields": {
                    "client": client,
                    "carrier_code": code,
                    "screenshot": path,
                    "page_url_file": str(url_file),
                }
            },
        )
    except Exception as exc:
        logger.warning(
            "scrape diagnostic could not be saved",
            extra={"fields": {"carrier_code": code, "error": type(exc).__name__}},
        )
