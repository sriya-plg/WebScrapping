"""Typed configuration for Hubbard Express Air Freight (e-Courier portal)."""
from __future__ import annotations

from pydantic import Field

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits
from app.carriers.shared.login import LoginConfig

HUBBARD_CARRIER_ID = 577
HUBBARD_CARRIER_CODE = "HUBB"
HUBBARD_CARRIER_NAME = "Hubbard Express Air Freight"
HUBBARD_TENANT_ID = "RJe5ZE7vGxtpGSsil1Z58"

DEFAULT_ECOURIER_API_BASE = (
    "https://hubbardexpress.e-courier.com/hubbardexpress/software/xml/ecJsonCustomerPortal.asmx"
)
DEFAULT_ECOURIER_PORTAL_ORIGIN = "https://portal.e-courier.com"

GUEST_SEARCH_ORDERS_PATH = "GuestSearchOrders"
GET_BRANDING_INFO_PATH = "GetBrandingInfo"
LOGIN_PATH = "Login"
SEARCH_ORDERS_PATH = "SearchOrders"
GET_JSON_ORDER_PATH = "GetJsonOrder"

DEFAULT_HUBBARD_BLOCK_MARKERS: tuple[str, ...] = (
    "just a moment",
    "verify you are human",
    "performing security verification",
    "attention required",
    "cf-turnstile-response",
    "to track your order, please complete the captcha below",
    "recaptcha",
    "hcaptcha",
)

# Exact single-letter e-Courier OrderStatus codes (matched strictly by exact value, never substring).
ECOURIER_SINGLE_LETTER_STATUS_MAP: dict[str, str] = {
    "N": "BOOKED",
    "A": "IN_TRANSIT",
    "Q": "BOOKED",
    "I": "DELIVERED",
    "P": "DELIVERED",
    "X": "EXCEPTION",
}

# Human-readable e-Courier status phrases (safe for substring/text matching).
DEFAULT_HUBBARD_STATUS_MAP: dict[str, str] = {
    "New": "BOOKED",
    "Booked": "BOOKED",
    "Created": "BOOKED",
    "Approved": "BOOKED",
    "Queued": "BOOKED",
    "Picked Up": "PICKED_UP",
    "PickedUp": "PICKED_UP",
    "Picked": "PICKED_UP",
    "Dispatched": "IN_TRANSIT",
    "In Transit": "IN_TRANSIT",
    "En Route": "IN_TRANSIT",
    "Arrived": "IN_TRANSIT",
    "Out for Delivery": "OUT_FOR_DELIVERY",
    "Out For Delivery": "OUT_FOR_DELIVERY",
    "Delivered": "DELIVERED",
    "Completed": "DELIVERED",
    "Complete": "DELIVERED",
    "POD": "DELIVERED",
    "Deleted": "EXCEPTION",
    "Cancelled": "EXCEPTION",
    "Canceled": "EXCEPTION",
    "On Hold": "EXCEPTION",
    "Attempted": "EXCEPTION",
    "Exception": "EXCEPTION",
}


class HubbardExpressConfig(CarrierDefinition):
    """Static definition for Hubbard Express Air Freight (e-Courier).

    Runtime values (``tracking_url``, ``bill_to``, ``password``) come from the
    backend ``CarrierConfig`` (with DES-decrypted credentials) or environment vars.
    """

    carrier_id: int = HUBBARD_CARRIER_ID
    tenant_id: str = HUBBARD_TENANT_ID
    ecourier_api_base: str = DEFAULT_ECOURIER_API_BASE
    portal_origin: str = DEFAULT_ECOURIER_PORTAL_ORIGIN

    guest_link_selector: str = 'a:has-text("Continue as a guest")'
    order_input_selector: str = 'input[placeholder*="19470"], input[aria-label*="Order Number" i]'
    zip_input_selector: str = 'input[placeholder*="90210"], input[aria-label*="Destination Zip" i]'
    submit_selector: str = '[data-testid="submit-button"], button:has(svg), button[type="submit"]'
    captcha_modal_selector: str = '[data-testid="captcha-modal"], [data-testid="recaptcha-component"]'

    response_url_pattern: str = (
        r"(?i)ecJsonCustomerPortal\.asmx/(GuestSearchOrders|SearchOrders|GetJsonOrder)"
    )

    require_dest_zip_in_guest_mode: bool = True
    search_window_days: int = 180
    default_timezone: str = "CT"
    page_size: int = 10
    filter_auth: bool = False
    http_timeout_s: float = 25.0
    http_retries: int = 2

    status_map: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_HUBBARD_STATUS_MAP))


HUBBARD_EXPRESS_CONFIG = HubbardExpressConfig(
    code=HUBBARD_CARRIER_CODE,
    name=HUBBARD_CARRIER_NAME,
    aliases=("HUBBARD", "HUBBARD_EXPRESS", str(HUBBARD_CARRIER_ID)),
    browser=BrowserConfig(
        engine="playwright_stealth",
        headless=True,
        persist_state=True,
        timezone_id="America/Chicago",
    ),
    limits=CarrierLimits(
        retries=2,
        max_concurrency=1,
        min_delay_s=1.0,
        max_delay_s=3.0,
        breaker_threshold=3,
        breaker_cooldown_s=1800,
    ),
    login=LoginConfig(
        enabled=False,
        required=False,
        username_selector='input[placeholder*="username" i], input[aria-label*="User Name" i]',
        password_selector='input[type="password"], input[placeholder*="password" i]',
        submit_selector='button:has-text("Log in")',
        timeout_s=25.0,
    ),
    block_markers=DEFAULT_HUBBARD_BLOCK_MARKERS,
    batch_size=1,
    landing_settle_s=2.0,
    action_min_delay_s=0.4,
    action_max_delay_s=1.2,
    inter_pro_delay_s=1.0,
    inter_batch_delay_s=1.5,
    response_timeout_s=25.0,
    idle_window_s=2.0,
    return_to_tracking_after_submit=False,
    retry_missing_individually=False,
)
