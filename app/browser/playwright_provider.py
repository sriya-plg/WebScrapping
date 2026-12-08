"""Playwright provider. engine='playwright' (+playwright-stealth) or engine='patchright' (undetected fork,
same API). Prefers capturing the JSON the page itself fetches over DOM scraping."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
from pathlib import Path
from typing import Any

from app.browser.base import BrowserConfig, BrowserProvider, BrowserSession
from app.browser.playwright_session import _PWSession, response_log_url
from app.browser.session_utils import resolve_headless
from app.observability.tracing import traced_step

logger = logging.getLogger(__name__)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _attach_page_listeners(page: Any, context: Any = None) -> None:
    scraper_debug = os.environ.get("SCRAPER_DEBUG", "0").lower() in ("1", "true", "yes")

    def _on_console(msg):
        if scraper_debug:
            logger.debug("browser console [%s]: %s", msg.type, msg.text)
        elif msg.type in ("error", "warning"):
            logger.info("browser console [%s]: %s", msg.type, msg.text)

    def _on_pageerror(err):
        logger.warning("browser pageerror: %s", err)

    def _on_requestfailed(req):
        fail_text = req.failure or "unknown failure"
        if scraper_debug:
            logger.debug("browser request failed: %s | %s", response_log_url(req.url), fail_text)

    def _on_crash():
        logger.error("browser page crashed")

    def _on_response(resp):
        if resp.status >= 400:
            if scraper_debug:
                logger.debug("browser response >= 400: status=%s url=%s", resp.status, response_log_url(resp.url))
            else:
                logger.warning("browser response >= 400: status=%s url=%s", resp.status, response_log_url(resp.url))

    def _on_frame(frame):
        if scraper_debug:
            logger.debug("browser frame attached: %s", frame.url or "<about:blank>")

    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)
    page.on("requestfailed", _on_requestfailed)
    page.on("crash", _on_crash)
    page.on("response", _on_response)
    try:
        page.on("frameattached", _on_frame)
    except Exception:
        pass


async def _apply_stealth(context) -> None:
    try:  # playwright-stealth >= 2.x
        from playwright_stealth import Stealth

        await Stealth().apply_stealth_async(context)
        return
    except ImportError:
        pass
    try:  # 1.x
        from playwright_stealth import stealth_async

        context.on("page", lambda p: asyncio.create_task(stealth_async(p)))
    except ImportError:
        pass


class PlaywrightProvider(BrowserProvider):
    def __init__(self, cfg: BrowserConfig, state_dir: str, engine: str = "playwright", stealth: bool = True):
        self.cfg, self.state_dir, self.engine, self.stealth = cfg, Path(state_dir), engine, stealth
        self._pw = self._browser = None

    async def _start(self):
        if self._browser:
            return

        scraper_debug = os.environ.get("SCRAPER_DEBUG", "0").lower() in ("1", "true", "yes")
        if scraper_debug:
            os.environ.setdefault("DEBUG", "pw:api,pw:browser")

        if not self._pw:
            async with traced_step(1, "start playwright driver", extra={"engine": self.engine}):
                if self.engine == "patchright":
                    from patchright.async_api import async_playwright
                else:
                    from playwright.async_api import async_playwright
                self._pw = await async_playwright().start()

        if not self._browser:
            headless = resolve_headless(self.cfg.headless)

            kw: dict[str, Any] = {"headless": headless, "timeout": 60_000}
            if self.cfg.channel:
                kw["channel"] = self.cfg.channel
            if self.cfg.proxy:
                kw["proxy"] = self.cfg.proxy
            args = []
            if self.engine == "playwright":
                args.append("--disable-blink-features=AutomationControlled")
            env_cdp_port = os.environ.get("REMOTE_DEBUGGING_PORT")
            cdp_port = int(env_cdp_port) if env_cdp_port is not None else _free_port()
            logger.info("chrome remote debugging port=%s", cdp_port)
            if not any(a.startswith("--remote-debugging-port") for a in args):
                args.append(f"--remote-debugging-port={cdp_port}")
            kw["args"] = args
            self.cdp_url = f"http://127.0.0.1:{cdp_port}"

            exec_path = "unknown"
            try:
                exec_path = getattr(self._pw.chromium, "executable_path", "unknown")
            except Exception:
                pass

            async with traced_step(
                2,
                "launch browser",
                extra={
                    "browser_type": "chromium",
                    "headless": headless,
                    "channel": self.cfg.channel or "default",
                    "executable_path": exec_path,
                    "args": kw.get("args", []),
                },
            ):
                try:
                    self._browser = await self._pw.chromium.launch(**kw)
                except Exception as exc:
                    if kw.get("channel"):
                        logger.warning(
                            "launching browser with channel=%r failed: %s; falling back to default chromium",
                            kw["channel"],
                            exc,
                        )
                        kw.pop("channel", None)
                        self._browser = await self._pw.chromium.launch(**kw)
                    else:
                        raise
                if self._browser:
                    try:
                        self._browser.on("disconnected", lambda: logger.warning("browser disconnected"))
                    except Exception:
                        pass

    async def open_session(self, key: str) -> BrowserSession:
        await self._start()
        state = self.state_dir / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}.json"
        ctx_kw: dict[str, Any] = dict(
            locale=self.cfg.locale,
            timezone_id=self.cfg.timezone_id,
            viewport={"width": self.cfg.viewport_w, "height": self.cfg.viewport_h},
        )
        if self.cfg.persist_state and state.exists():
            ctx_kw["storage_state"] = str(state)

        async with traced_step(
            3,
            "create context",
            extra={
                "viewport": f"{self.cfg.viewport_w}x{self.cfg.viewport_h}",
                "user_agent": "default",
                "locale": self.cfg.locale,
                "timezone": self.cfg.timezone_id,
                "has_proxy": bool(self.cfg.proxy),
            },
        ):
            context = await self._browser.new_context(**ctx_kw)
            if os.environ.get("SCRAPER_TRACE", "0").lower() in ("1", "true", "yes"):
                try:
                    await context.tracing.start(screenshots=True, snapshots=True, sources=True)
                except Exception as exc:
                    logger.warning("could not start playwright tracing: %s", exc)

        async with traced_step(4, "apply stealth / patches", extra={"stealth": self.stealth, "engine": self.engine}):
            if self.stealth and self.engine == "playwright":
                await _apply_stealth(context)

        async with traced_step(5, "new page"):
            page = await context.new_page()

        async with traced_step(6, "attach listeners"):
            _attach_page_listeners(page, context)

        return _PWSession(
            context,
            page,
            state if self.cfg.persist_state else None,
            self.cfg.nav_timeout_s,
            cdp_url=getattr(self, "cdp_url", None),
        )

    async def close(self):
        try:
            if self._browser:
                await self._browser.close()
            if self._pw:
                await self._pw.stop()
        except Exception as exc:
            logger.warning("error stopping playwright browser/driver: %s", exc)
        finally:
            self._browser = self._pw = None
