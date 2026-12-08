"""Failure diagnostic artifacts and anti-bot block-page detection."""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Common markers indicating bot challenges, WAF blocks, or access denial
BLOCK_PAGE_MARKERS = [
    "access denied",
    "captcha",
    "verify you are human",
    "cloudflare",
    "reference #",
    "request blocked",
    "attention required",
    "just a moment",
    "security check",
    "incident id",
    "ray id",
]


async def save_failure_artifacts(
    page: Any,
    context: Any,
    run_id: str,
    carrier_code: str,
    step_name: str,
    diagnostics_dir: str | Path = "logs/diagnostics",
) -> dict[str, str]:
    """Capture screenshot, full HTML, metadata, and optional trace zip on step failure."""
    saved: dict[str, str] = {}
    if not page:
        return saved

    try:
        clean_run = re.sub(r"[^\w.-]+", "_", run_id or "norun")
        clean_carrier = re.sub(r"[^\w.-]+", "_", carrier_code or "carrier")
        clean_step = re.sub(r"[^\w.-]+", "_", step_name or "step")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")

        out_dir = Path(diagnostics_dir) / clean_run / f"{clean_carrier}_{clean_step}_{ts}"
        out_dir.mkdir(parents=True, exist_ok=True)

        # 1. Screenshot (.png)
        try:
            screenshot_path = out_dir / "screenshot.png"
            await page.screenshot(path=str(screenshot_path), full_page=True, timeout=5000)
            saved["screenshot"] = str(screenshot_path)
        except Exception as exc:
            saved["screenshot"] = f"failed: {exc}"

        # 2. Page HTML (.html)
        try:
            html_path = out_dir / "page.html"
            content = await page.content()
            html_path.write_text(content, encoding="utf-8")
            saved["html"] = str(html_path)
        except Exception as exc:
            saved["html"] = f"failed: {exc}"

        # 3. URL and Title (.txt)
        try:
            info_path = out_dir / "info.txt"
            cur_url = page.url
            title = await page.title()
            info_text = (
                f"timestamp: {datetime.now(timezone.utc).isoformat()}\n"
                f"carrier: {carrier_code}\n"
                f"step: {step_name}\n"
                f"url: {cur_url}\n"
                f"title: {title}\n"
            )
            info_path.write_text(info_text, encoding="utf-8")
            saved["info"] = str(info_path)
        except Exception as exc:
            saved["info"] = f"failed: {exc}"

        # 4. Optional Playwright trace zip if SCRAPER_TRACE=1
        if os.environ.get("SCRAPER_TRACE", "0").lower() in ("1", "true", "yes") and context:
            try:
                trace_path = out_dir / "trace.zip"
                await context.tracing.stop(path=str(trace_path))
                saved["trace"] = str(trace_path)
            except Exception as exc:
                saved["trace"] = f"failed: {exc}"

        logger.info(
            "failure artifacts saved | carrier=%s step=%s artifacts=%s",
            carrier_code,
            step_name,
            saved,
        )
    except Exception as exc:
        logger.warning("failed to save failure artifacts: %s", exc)

    return saved


def check_block_page(
    page_text: str | None,
    url: str | None,
    status: int | None,
    title: str | None,
) -> str | None:
    """Check if the response or page text matches anti-bot / block page patterns."""
    if status in (403, 429) or (status and status >= 500):
        return f"HTTP {status}"

    combined = f"{title or ''} {url or ''} {page_text or ''}".lower()
    for marker in BLOCK_PAGE_MARKERS:
        if marker in combined:
            return f"marker: {marker}"
    return None
