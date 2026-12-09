"""Typed base configuration for TryPallet-hosted cartage carriers."""
from __future__ import annotations

from pydantic import Field

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits

DEFAULT_TRYPALLET_PORTAL_URL = "https://app.trypallet.com"
DEFAULT_TRYPALLET_GRAPHQL_URL = "https://api.trypallet.com/graphql"
DEFAULT_TRYPALLET_ORDERS_PATH = "/customer-portal/orders/all"

DEFAULT_TRYPALLET_BLOCK_MARKERS: tuple[str, ...] = (
    "just a moment",
    "verify you are human",
    "attention required",
    "captcha",
    "hcaptcha",
    "recaptcha",
    "cloudflare turnstile",
    "two-factor",
    "verification code",
    "multi-factor",
)


class TryPalletCarrierDefinition(CarrierDefinition):
    """Static definition for a carrier operating on the TryPallet customer portal.

    Runtime secrets (``tracking_url``, ``bill_to``, ``password``) are deliberately
    excluded and come from backend ``CarrierConfig`` or environment configuration.
    """

    company_uuid: str
    company_name: str
    company_name_prefix: str
    scac: str
    default_timezone: str

    graphql_url: str = DEFAULT_TRYPALLET_GRAPHQL_URL
    portal_url: str = DEFAULT_TRYPALLET_PORTAL_URL
    orders_path: str = DEFAULT_TRYPALLET_ORDERS_PATH

    page_size: int = 25
    max_pages: int = 10
    station_prefix_strip: bool = True
    fetch_eta: bool = True
    fetch_documents: bool = False

    order_status_map: dict[str, str] = Field(default_factory=dict)
    detailed_status_map: dict[str, str] = Field(default_factory=dict)

    browser: BrowserConfig = Field(
        default_factory=lambda: BrowserConfig(
            engine="playwright_stealth",
            headless=True,
            persist_state=True,
        )
    )
    limits: CarrierLimits = Field(
        default_factory=lambda: CarrierLimits(
            retries=2,
            max_concurrency=1,
            min_delay_s=0.5,
            max_delay_s=1.5,
            breaker_threshold=3,
            breaker_cooldown_s=1800,
        )
    )
    block_markers: tuple[str, ...] = DEFAULT_TRYPALLET_BLOCK_MARKERS
    batch_size: int = 25
    landing_settle_s: float = 0.5
    inter_pro_delay_s: float = 0.2
    inter_batch_delay_s: float = 0.5
    return_to_tracking_after_submit: bool = False
    retry_missing_individually: bool = False

    @property
    def portal_orders_url(self) -> str:
        """Full customer portal orders listing URL."""
        return f"{self.portal_url.rstrip('/')}/{self.orders_path.lstrip('/')}"
