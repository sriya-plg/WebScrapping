"""Environment-driven application operational settings.

Carrier selectors, parsing rules, and browser behavior live inside ``app/carriers/<carrier>/``.
Tracking URLs, active flags, billTo, and processing cadence come from the backend API.
"""
from __future__ import annotations

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BackendSettings(_Strict):
    base_url: str = "https://plgtst.pegasuslogistics.com"
    token_env: str = "TRACKER_API_TOKEN"
    carrier_activity_path: str = "/api/orderentry/AddCarrierActivity"
    carrier_activity_auth: bool = False
    carrier_config_path: str = "/api/orderentry/GetCarrierConfigurationDetails"
    shipments_path: str = "/api/orderentry/GetCarrierShipmentDetails"
    carrier_config_method: Literal["GET", "POST"] = "GET"
    timeout_seconds: float = 30.0
    retry_attempts: int = 3
    auth_header: str = "Authorization"
    auth_scheme: str = "Bearer"


class ScheduleSettings(_Strict):
    interval_hours: float = 3.0
    jitter_minutes: int = 0
    seed: str = "tracker"


class AlertSettings(_Strict):
    webhook_url: str | None = None
    dedupe_hours: int = 6


class AppSettings(_Strict):
    """Non-carrier operational settings loaded from environment variables."""

    log_level: str = "INFO"
    log_format: Literal["console", "json"] = "console"
    logs_dir: str = "logs"
    browser_state_dir: str = "app/runtime/browser"
    debug_dir: str = "app/runtime/debug"
    backend: BackendSettings = Field(default_factory=BackendSettings)
    schedule: ScheduleSettings = Field(default_factory=ScheduleSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    dry_run: bool = False
    post_errors_to_tms: bool = False
    max_concurrent_carriers: int = Field(default=1, ge=1)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes"}


def load_settings() -> AppSettings:
    """Load operational settings from environment variables."""
    backend = BackendSettings(
        base_url=os.environ.get("TRACKER_BASE_URL", "https://plgtst.pegasuslogistics.com"),
        token_env=os.environ.get("TRACKER_TOKEN_ENV", "TRACKER_API_TOKEN"),
        carrier_config_path=os.environ.get(
            "CARRIER_CONFIG_PATH", "/api/orderentry/GetCarrierConfigurationDetails"
        ),
        shipments_path=os.environ.get("SHIPMENTS_PATH", "/api/orderentry/GetCarrierShipmentDetails"),
        carrier_config_method=os.environ.get("CARRIER_CONFIG_METHOD", "GET").upper(),
        carrier_activity_path=os.environ.get(
            "CARRIER_ACTIVITY_PATH", "/api/orderentry/AddCarrierActivity"
        ),
        carrier_activity_auth=_env_bool("CARRIER_ACTIVITY_AUTH", False),
        timeout_seconds=float(os.environ.get("BACKEND_TIMEOUT_SECONDS", "30")),
        retry_attempts=int(os.environ.get("BACKEND_RETRY_ATTEMPTS", "3")),
        auth_header=os.environ.get("BACKEND_AUTH_HEADER", "Authorization"),
        auth_scheme=os.environ.get("BACKEND_AUTH_SCHEME", "Bearer"),
    )
    max_concurrent = max(1, int(os.environ.get("MAX_CONCURRENT_CARRIERS", "1")))
    return AppSettings(
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        log_format=os.environ.get("LOG_FORMAT", "console"),
        logs_dir=os.environ.get("LOGS_DIR", "logs"),
        browser_state_dir=os.environ.get("BROWSER_STATE_DIR", "app/runtime/browser"),
        debug_dir=os.environ.get("SCRAPER_DEBUG_DIR", "app/runtime/debug"),
        backend=backend,
        schedule=ScheduleSettings(
            interval_hours=float(os.environ.get("RUN_INTERVAL_HOURS", "3")),
            jitter_minutes=0,
        ),
        alerts=AlertSettings(webhook_url=os.environ.get("ALERT_WEBHOOK_URL") or None),
        dry_run=_env_bool("DRY_RUN", False),
        post_errors_to_tms=_env_bool("POST_ERRORS_TO_TMS", False),
        max_concurrent_carriers=max_concurrent,
    )
