"""Shared test doubles and helpers for carrier test suites."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.browser.base import BrowserProvider, BrowserSession, CapturedResponse
from app.models import CarrierConfig, ShipmentRef, TrackingJob


class MockSession(BrowserSession):
    def __init__(
        self,
        responses_by_input: dict[str, list[CapturedResponse]] | None = None,
        *,
        failures: set[str] | None = None,
        visible_selectors: set[str] | None = None,
        eval_results: dict[str, Any] | None = None,
        detail_responses_by_selector: dict[str, list[CapturedResponse]] | None = None,
    ):
        self.responses_by_input = responses_by_input or {}
        self.failures = set(failures or [])
        self.visible_selectors = set(visible_selectors or [])
        self.eval_results = eval_results or {}
        self.detail_responses_by_selector = detail_responses_by_selector or {}
        self.input_value = ""
        self.inputs: list[str] = []
        self.filled_values: dict[str, str] = {}
        self.typed_chunks: list[tuple[str, float, bool]] = []
        self.presses: list[str] = []
        self.clicked_selectors: list[tuple[str, bool]] = []
        self.clicks = 0
        self.listener = False
        self.last_clicked_selector = ""
        self.urls: list[str] = []
        self.closed = False
        self.state_saved = False
        self.tag_entries: list[str] = []

    async def goto(self, url: str) -> None:
        self.urls.append(url)

    async def fill(self, selector: str, value: str, human: bool = True, frame: str | None = None) -> None:
        self.input_value = value
        self.filled_values[selector] = value

    async def set_input_value(self, selector: str, value: str, frame: str | None = None) -> None:
        self.input_value = value
        self.filled_values[selector] = value

    async def type_text(
        self,
        selector: str,
        text: str,
        delay_ms: float = 0,
        clear: bool = False,
        frame: str | None = None,
    ) -> None:
        if clear:
            self.input_value = text
        else:
            self.input_value += text
        self.typed_chunks.append((text, delay_ms, clear))

    async def get_value(self, selector: str, frame: str | None = None) -> str:
        return self.input_value

    async def click(self, selector: str, frame: str | None = None, force: bool = False) -> None:
        self.clicks += 1
        self.clicked_selectors.append((selector, force))
        self.last_clicked_selector = selector
        if self.listener:
            key = ",".join(self.tag_entries) if self.tag_entries else self.input_value
            self.inputs.append(key)
            if key in self.failures:
                raise RuntimeError("mock click failed")

    async def press(self, selector: str, key: str, frame: str | None = None) -> None:
        self.presses.append(key)
        if key in ("Enter", "Return") and self.input_value:
            self.tag_entries.append(self.input_value)
            self.input_value = ""

    async def select_option(self, selector: str, value: str, frame: str | None = None) -> None:
        pass

    async def wait_for_selector(self, selector: str, timeout_s: float = 20, frame: str | None = None) -> bool:
        return True

    async def is_visible(self, selector: str, frame: str | None = None) -> bool:
        return selector in self.visible_selectors

    async def evaluate(self, expression: str, arg: Any = None) -> Any:
        for pattern, res in self.eval_results.items():
            if pattern in expression:
                return res
        return None

    async def discover_search_box(self) -> dict | None:
        return None

    async def capture_all(self, action, timeout_s: float = 30, settle_s: float = 1, until=None):
        self.listener = True
        try:
            await action()
            if self.last_clicked_selector in self.detail_responses_by_selector:
                return self.detail_responses_by_selector[self.last_clicked_selector]
            lookup = ",".join(self.tag_entries) if self.tag_entries else self.input_value
            self.tag_entries.clear()
            return self.responses_by_input.get(lookup, [])
        finally:
            self.listener = False

    async def looks_blocked(self, markers: list[str] | None = None) -> bool:
        return False

    async def save_debug(self, path: str) -> str:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"mock screenshot")
        return path

    def current_url(self) -> str:
        return self.urls[-1] if self.urls else "https://carrier.test/track?token=mock"

    async def save_state(self) -> None:
        self.state_saved = True

    async def close(self) -> None:
        self.closed = True


class MockProvider(BrowserProvider):
    def __init__(self, session: BrowserSession):
        self.session = session

    async def open_session(self, key: str) -> BrowserSession:
        return self.session

    async def close(self) -> None:
        pass


def make_carrier_config(
    *,
    carrier_code: str,
    carrier_name: str = "Test Carrier",
    tracking_url: str = "https://carrier.test/track",
    bill_to: int = 134034,
    customer_name: str = "Calix",
    processing_frequency: int | None = 0,
    processing_delay: int | None = 0,
) -> CarrierConfig:
    return CarrierConfig(
        id=1,
        carrierName=carrier_name,
        carrierCode=carrier_code,
        trackingUrl=tracking_url,
        billTo=bill_to,
        customerName=customer_name,
        processingFrequency=processing_frequency,
        processingDelay=processing_delay,
        isActive=True,
    )


def make_jobs(
    pros: list[str],
    *,
    carrier_code: str,
    carrier_name: str = "Test Carrier",
    tracking_url: str = "https://carrier.test/track",
    bill_to: int = 134034,
) -> list[TrackingJob]:
    config = make_carrier_config(
        carrier_code=carrier_code,
        carrier_name=carrier_name,
        tracking_url=tracking_url,
        bill_to=bill_to,
    )
    return [
        TrackingJob(
            carrier=config,
            shipment=ShipmentRef(housebill=f"HB{i}", proNumber=pro, vendorId=carrier_code),
            search_by="proNumber",
            search_value=pro,
        )
        for i, pro in enumerate(pros, start=1)
    ]
