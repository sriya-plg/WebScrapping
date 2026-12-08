"""Playwright-backed BrowserSession implementation for DOM interaction and JSON network capture."""
from __future__ import annotations

import asyncio
import os
import random
import time
from pathlib import Path
from urllib.parse import urlsplit

from app.browser.base import (
    DEFAULT_BLOCK_MARKERS,
    BrowserSession,
    CapturedResponse,
)
from app.browser.discovery import DISCOVER_LOGIN_FORM_JS, DISCOVER_SEARCH_BOX_JS


def response_log_url(url: str) -> str:
    """Strip query/fragment from a URL before logging."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


class _PWSession(BrowserSession):
    def __init__(self, context, page, state_path: Path | None, nav_timeout_s: float, cdp_url: str | None = None):
        self.context, self.page, self.state_path = context, page, state_path
        self.cdp_url = cdp_url
        page.set_default_timeout(nav_timeout_s * 1000)

    def _target(self, selector: str, frame: str | None = None):
        if frame:
            return self.page.frame_locator(frame).locator(selector)
        return self.page.locator(selector).first

    async def goto(self, url):
        resp = await self.page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(random.uniform(0.8, 2.2))
        return resp

    async def fill(self, selector, value, human=True, frame=None):
        target = self._target(selector, frame).first
        await target.click()
        if human:
            await target.fill("")
            if hasattr(target, "press_sequentially"):
                await target.press_sequentially(value, delay=random.randint(45, 140))
            else:
                await target.type(value, delay=random.randint(45, 140))
        else:
            await target.fill(value)

    async def type_text(self, selector, text, delay_ms=0, clear=False, frame=None):
        target = self._target(selector, frame).first
        if clear:
            await target.click()
            await target.fill("")
        else:
            await target.focus()
        if not text:
            return
        if delay_ms > 0:
            if hasattr(target, "press_sequentially"):
                await target.press_sequentially(text, delay=delay_ms)
            else:
                await target.type(text, delay=delay_ms)
        else:
            if clear:
                await target.fill(text)
            else:
                if hasattr(target, "press_sequentially"):
                    await target.press_sequentially(text)
                else:
                    await target.type(text)

    async def get_value(self, selector, frame=None):
        try:
            target = self._target(selector, frame).first
            return await target.input_value()
        except Exception:
            return ""

    async def set_input_value(self, selector, value, frame=None):
        """Set textarea/input value and notify React/Vue controlled components."""
        target = self._target(selector, frame).first
        await target.click()

        async def _apply() -> None:
            await target.evaluate(
                """(el, v) => {
                    el.focus();
                    el.value = v;
                    el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertFromPaste' }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                value,
            )

        norm = lambda t: (t or "").replace("\r\n", "\n")
        await _apply()
        if norm(await target.input_value()) != norm(value):
            await target.fill(value)
        if norm(await target.input_value()) != norm(value):
            await _apply()

    async def click(self, selector, frame=None, force=False):
        await asyncio.sleep(random.uniform(0.3, 0.9))
        target = self._target(selector, frame).first
        await target.click(force=force)

    async def press(self, selector, key, frame=None):
        await asyncio.sleep(random.uniform(0.3, 0.9))
        target = self._target(selector, frame).first
        await target.press(key)

    async def wait_ready(self, submit_selector: str | None, timeout_s: float = 10) -> None:
        """Wait until submit control is visible and enabled (Angular forms e.g. Estes)."""
        if not submit_selector:
            return
        target = self.page.locator(submit_selector).first
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if await target.is_visible() and await target.is_enabled():
                    return
            except Exception:
                pass
            await asyncio.sleep(0.25)

    async def select_option(self, selector, value, frame=None):
        target = self._target(selector, frame).first
        await target.select_option(value)

    async def wait_for_selector(self, selector, timeout_s=20, frame=None):
        try:
            root = self.page.frame_locator(frame) if frame else self.page
            target = root.locator(selector)
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                count = await target.count()
                for index in range(count):
                    item = target.nth(index)
                    try:
                        if await item.is_visible():
                            return True
                    except Exception:
                        continue
                await asyncio.sleep(0.25)
            return False
        except Exception:
            return False

    async def is_visible(self, selector, frame=None):
        try:
            target = self._target(selector, frame).first
            return await target.is_visible()
        except Exception:
            return False

    async def evaluate(self, expression, arg=None):
        if arg is not None:
            return await self.page.evaluate(expression, arg)
        return await self.page.evaluate(expression)

    async def discover_search_box(self):
        try:
            return await self.page.evaluate(DISCOVER_SEARCH_BOX_JS)
        except Exception:
            return None

    async def discover_login_form(self):
        try:
            return await self.page.evaluate(DISCOVER_LOGIN_FORM_JS)
        except Exception:
            return None

    async def capture_all(
        self,
        action,
        timeout_s=30,
        settle_s=1.0,
        until=None,
    ):
        found: list[CapturedResponse] = []
        tasks: list[asyncio.Task] = []
        last = [time.monotonic()]
        capture_started = time.monotonic()
        async def handle(resp):
            content_type = (resp.headers.get("content-type") or "").lower()
            is_json = "json" in content_type or content_type.endswith("+json")
            if not is_json:
                return

            try:
                data = await asyncio.wait_for(resp.json(), timeout=10.0)
            except Exception:
                return

            req_method = (getattr(getattr(resp, "request", None), "method", "") or "GET").upper()
            duration_ms = round((time.monotonic() - capture_started) * 1000, 1)
            found.append(CapturedResponse(resp.url, resp.status, data, method=req_method, duration_ms=duration_ms))
            last[0] = time.monotonic()

        listener = lambda resp: tasks.append(asyncio.create_task(handle(resp)))
        self.page.on("response", listener)

        try:
            await action()
            start = time.monotonic()
            while time.monotonic() - start < timeout_s:
                await asyncio.sleep(0.25)
                quiet = time.monotonic() - last[0] >= settle_s

                if until and until(found):
                    await asyncio.sleep(settle_s)
                    break
                if until is not None and found and quiet:
                    break
                if until is None and found and quiet:
                    break
        finally:
            self.page.remove_listener("response", listener)
            if tasks:
                _done, pending = await asyncio.wait(tasks, timeout=2.0)
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

        return found

    async def save_debug(self, path: str) -> str:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        await self.page.screenshot(path=str(target), full_page=True)
        return str(target)

    def current_url(self) -> str:
        return self.page.url

    async def looks_blocked(self, markers=None):
        try:
            text = ((await self.page.title()) + " " + (await self.page.inner_text("body"))[:2000]).lower()
        except Exception:
            return False
        return any(m in text for m in (markers or DEFAULT_BLOCK_MARKERS))

    async def save_state(self):
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            await self.context.storage_state(path=str(self.state_path))
            os.chmod(self.state_path, 0o600)

    async def close(self):
        try:
            await self.save_state()
        except Exception:
            pass
        finally:
            try:
                await self.context.close()
            except Exception:
                pass
