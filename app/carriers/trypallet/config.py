"""Typed unified configuration for TryPallet-hosted cartage carriers (SPEC, BATO, and future codes)."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.browser.base import BrowserConfig
from app.carriers.base import CarrierDefinition, CarrierLimits
from app.carriers.shared.login import LoginConfig

DEFAULT_TRYPALLET_PORTAL_URL = "https://app.trypallet.com"
DEFAULT_TRYPALLET_GRAPHQL_URL = "https://api.trypallet.com/graphql"
DEFAULT_TRYPALLET_ORDERS_PATH = "/customer-portal/orders/all"
DEFAULT_TRYPALLET_TIMEZONE = "America/New_York"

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


class TryPalletCompanyProfile(BaseModel):
    """Per-carrier company metadata on the shared TryPallet portal."""

    model_config = ConfigDict(extra="forbid")

    code: str
    name: str
    aliases: tuple[str, ...] = ()
    company_uuid: str
    company_name: str
    company_name_prefix: str
    scac: str
    default_timezone: str = DEFAULT_TRYPALLET_TIMEZONE
    station_prefix_strip: bool = True
    compact_candidates: bool = False


TRYPALLET_COMPANIES: dict[str, TryPalletCompanyProfile] = {
    "SPEC": TryPalletCompanyProfile(
        code="SPEC-MCO",
        name="Special Service Freight Co. of the Carolinas",
        aliases=("SPEC", "SSFH", "SPECIAL_SERVICE", "SPEC_FREIGHT"),
        company_uuid="6ddf831b-bae2-48b3-b278-211f5fd17a18",
        company_name="SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC",
        company_name_prefix="SPEC",
        scac="SSFH",
        default_timezone="America/New_York",
        station_prefix_strip=True,
        compact_candidates=False,
    ),
    "BATO": TryPalletCompanyProfile(
        code="BATO-BTR",
        name="Baton Rouge Cargo",
        aliases=("BATO", "BRBF", "BATON_ROUGE", "BATON_ROUGE_CARGO"),
        company_uuid="25727df7-6997-4623-809f-345fb50e337b",
        company_name="Baton Rouge Cargo",
        company_name_prefix="BATO",
        scac="BRBF",
        default_timezone="America/Chicago",
        station_prefix_strip=True,
        compact_candidates=True,
    ),
}

_PROFILE_BY_KEY: dict[str, TryPalletCompanyProfile] = {
    ident.strip().upper(): profile
    for profile in TRYPALLET_COMPANIES.values()
    for ident in (profile.code, *profile.aliases)
    if ident.strip()
}


def resolve_trypallet_profile(carrier_code: str | None) -> TryPalletCompanyProfile | None:
    """Resolve a backend ``carrierCode`` or alias to its TryPallet company profile."""
    key = str(carrier_code or "").strip().upper()
    if not key:
        return None
    if key in _PROFILE_BY_KEY:
        return _PROFILE_BY_KEY[key]
    for ident, profile in _PROFILE_BY_KEY.items():
        if key.startswith(f"{ident}-") or key.startswith(f"{ident}_"):
            return profile
    return None


class TryPalletConfig(CarrierDefinition):
    """Static definition for the unified TryPallet customer portal scraper.

    Runtime credentials and URLs (``tracking_url``, ``bill_to``, ``password``) come from
    the decrypted backend ``CarrierConfig``.
    """

    graphql_url: str = DEFAULT_TRYPALLET_GRAPHQL_URL
    portal_url: str = DEFAULT_TRYPALLET_PORTAL_URL
    orders_path: str = DEFAULT_TRYPALLET_ORDERS_PATH
    default_timezone: str = DEFAULT_TRYPALLET_TIMEZONE

    companies: dict[str, TryPalletCompanyProfile] = Field(
        default_factory=lambda: dict(TRYPALLET_COMPANIES)
    )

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
    login: LoginConfig = Field(
        default_factory=lambda: LoginConfig(
            username_selector="#email",
            password_selector="#password",
            submit_selector='button[type="submit"]',
            required=True,
            timeout_s=25.0,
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


TRYPALLET_CONFIG = TryPalletConfig(
    code="TRYPALLET",
    name="TryPallet Customer Portal",
    aliases=tuple(
        dict.fromkeys(
            ident
            for profile in TRYPALLET_COMPANIES.values()
            for ident in (profile.code, *profile.aliases)
        )
    ),
)
