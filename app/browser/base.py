"""BrowserProvider abstraction and typed browser configuration."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

DEFAULT_BLOCK_MARKERS = [
    "just a moment",
    "verify you are human",
    "attention required",
    "cf-challenge",
    "checking your browser",
    "access denied",
    "unusual traffic",
]


class BrowserConfig(BaseModel):
    """Per-carrier browser engine and viewport settings."""

    model_config = ConfigDict(extra="forbid")

    engine: Literal["playwright_stealth", "patchright"] = "playwright_stealth"
    headless: bool = True
    channel: str | None = None
    locale: str = "en-US"
    timezone_id: str = "America/Chicago"
    viewport_w: int = 1366
    viewport_h: int = 820
    persist_state: bool = True
    proxy: dict[str, str] | None = None
    nav_timeout_s: float = 45.0


@dataclass
class CapturedResponse:
    url: str
    status: int
    json: Any | None


class BrowserSession(ABC):
    cdp_url: str | None = None

    @abstractmethod
    async def goto(self, url: str) -> None: ...

    @abstractmethod
    async def fill(self, selector: str, value: str, human: bool = True, frame: str | None = None) -> None: ...

    async def type_text(
        self,
        selector: str,
        text: str,
        delay_ms: float = 0,
        clear: bool = False,
        frame: str | None = None,
    ) -> None:
        """Type text into selector gradually or sequentially with delay_ms per character."""
        await self.fill(selector, text, human=bool(delay_ms > 0), frame=frame)

    async def get_value(self, selector: str, frame: str | None = None) -> str:
        """Retrieve current value of an input or textarea element."""
        return ""

    @abstractmethod
    async def click(self, selector: str, frame: str | None = None, force: bool = False) -> None: ...

    @abstractmethod
    async def press(self, selector: str, key: str, frame: str | None = None) -> None: ...

    @abstractmethod
    async def select_option(self, selector: str, value: str, frame: str | None = None) -> None: ...

    @abstractmethod
    async def wait_for_selector(self, selector: str, timeout_s: float = 20, frame: str | None = None) -> bool: ...

    @abstractmethod
    async def is_visible(self, selector: str, frame: str | None = None) -> bool: ...

    @abstractmethod
    async def evaluate(self, expression: str, arg: Any = None) -> Any: ...

    @abstractmethod
    async def discover_search_box(self) -> dict | None:
        """Best-guess {"input": css, "submit": css|None} for the page's main search/tracking box."""

    async def discover_login_form(self) -> dict | None:
        """Best-guess {"username": css|None, "password": css|None, "submit": css|None, "open": css|None}."""
        return None

    @abstractmethod
    async def capture_all(
        self,
        action: Callable[[], Awaitable[Any]],
        timeout_s: float = 30,
        settle_s: float = 1.0,
        until: Callable[[list[CapturedResponse]], bool] | None = None,
    ) -> list[CapturedResponse]:
        """Run `action`; return every JSON response captured until `until`, silence, or timeout."""

    @abstractmethod
    async def looks_blocked(self, markers: list[str] | None = None) -> bool: ...

    async def save_debug(self, path: str) -> str:
        raise NotImplementedError("browser session does not support diagnostic screenshots")

    def current_url(self) -> str:
        raise NotImplementedError("browser session does not expose its current URL")

    @abstractmethod
    async def save_state(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...


class BrowserProvider(ABC):
    @abstractmethod
    async def open_session(self, key: str) -> BrowserSession:
        """Open a browser session persisted under `key`."""

    @abstractmethod
    async def close(self) -> None: ...
