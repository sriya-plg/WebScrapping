"""Core domain models shared across backend intake, carriers, and TMS payload delivery."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

CaptureOutcome = str  # found | not_found | captured | error | missing


class CarrierConfig(BaseModel):
    """Carrier account configuration returned by the PLG backend."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id: int
    carrier_name: str = Field(alias="carrierName")
    carrier_code: str = Field(alias="carrierCode")
    tracking_url: str | None = Field(None, alias="trackingUrl")
    bill_to: int = Field(0, alias="billTo")
    customer_name: str | None = Field(None, alias="customerName")
    processing_frequency: int | None = Field(None, alias="processingFrequency")
    processing_delay: int | None = Field(None, alias="processingDelay")
    user_name: str | None = Field(None, alias="userName")
    password: SecretStr | None = None
    is_active: bool = Field(alias="isActive")
    created_by: int | None = Field(None, alias="createdBy")
    search_by: str = Field("proNumber", alias="searchBy")

    @field_validator("bill_to", mode="before")
    @classmethod
    def _coerce_bill_to(cls, value: Any) -> int:
        if value is None or value == "":
            return 0
        return int(value)


class ShipmentRef(BaseModel):
    """Shipment row returned by the backend shipment-intake API."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    bill_to: int | None = Field(default=None, alias="billTo")
    housebill: str
    pro_number: str = Field(alias="proNumber")
    vendor_id: str = Field(default="", alias="vendorId")
    carrier_code: str | None = Field(None, alias="carrierCode")
    service_level: str | None = Field(None, alias="serviceLevel")
    status: str | None = None

    @field_validator("bill_to", mode="before")
    @classmethod
    def _coerce_shipment_bill_to(cls, value: Any) -> int | None:
        if value in (None, ""):
            return None
        return int(value)

    @field_validator("housebill", mode="before")
    @classmethod
    def _housebill_as_str(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()


class TrackingJob(BaseModel):
    """Single tracking lookup tied to its backend carrier account and shipment."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    carrier: CarrierConfig
    shipment: ShipmentRef
    search_by: str
    search_value: str

    def __repr__(self) -> str:
        return (
            f"TrackingJob(carrier_code={self.carrier.carrier_code!r}, "
            f"bill_to={self.carrier.bill_to!r}, search_by={self.search_by!r}, "
            f"search_value={self.search_value!r}, credentials=<redacted>)"
        )


@dataclass(frozen=True, slots=True)
class JobContext:
    """Immutable runtime identity built from one backend CarrierConfig record."""

    client_id: str
    client_name: str
    account_id: str
    bill_to: str
    carrier_code: str
    tracking_url: str | None = None
    processing_frequency: float | None = None
    processing_delay: float | None = None

    @classmethod
    def from_carrier_config(cls, config: CarrierConfig) -> "JobContext":
        bill_to = str(config.bill_to)
        client_name = str(config.customer_name or bill_to or "default")
        return cls(
            client_id=client_name,
            client_name=client_name,
            account_id=str(config.id),
            bill_to=bill_to,
            carrier_code=str(config.carrier_code or "").strip().upper(),
            tracking_url=config.tracking_url,
            processing_frequency=config.processing_frequency,
            processing_delay=config.processing_delay,
        )


def _parse_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    match = re.search(r"-?\d[\d,]*\.?\d*", str(value))
    return float(match.group(0).replace(",", "")) if match else None


class TrackingEvent(BaseModel):
    """Canonical tracking event normalized by a carrier mapper."""

    model_config = ConfigDict(coerce_numbers_to_str=True, extra="ignore")

    timestamp: str | None = None
    description: str | None = None
    location: str | None = None
    status: str | None = None
    code: str | None = None
    timezone: str | None = None
    city: str | None = None
    state: str | None = None
    airport_code: str | None = None
    lat: float | None = None
    long: float | None = None

    @field_validator("lat", "long", mode="before")
    @classmethod
    def _coerce_coord(cls, value: Any) -> float | None:
        return _parse_number(value)


class TrackingResult(BaseModel):
    """Canonical shipment tracking model produced by every carrier mapper."""

    model_config = ConfigDict(coerce_numbers_to_str=True, extra="ignore")

    reference: str
    ref_type: str = "PRO"
    carrier_code: str
    bill_to: str
    status: str = "UNKNOWN"
    raw_status: str | None = None
    delivered: bool = False
    pickup_date: str | None = None
    delivery_date: str | None = None
    eta: str | None = None
    origin: str | None = None
    destination: str | None = None
    pieces: int | None = None
    weight: float | None = None
    service_level: str | None = None
    pod_name: str | None = None
    pod_datetime: str | None = None
    events: list[TrackingEvent] = Field(default_factory=list)
    scraped_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    raw: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)

    @field_validator("weight", mode="before")
    @classmethod
    def _validate_weight(cls, value: Any) -> float | None:
        return _parse_number(value)

    @field_validator("pieces", mode="before")
    @classmethod
    def _validate_pieces(cls, value: Any) -> int | None:
        parsed = _parse_number(value)
        return int(parsed) if parsed is not None else None


@dataclass
class ScrapeBatchResult:
    """Captured raw responses, outcomes, and failure metadata for one carrier batch."""

    requested: list[str]
    received: dict[str, Any] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    outcomes: dict[str, CaptureOutcome] = field(default_factory=dict)
    summaries: dict[str, dict[str, Any]] = field(default_factory=dict)
    failed_step: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    traceback_summary: str | None = None
    first_error: str | None = None

    def scrape_items(self) -> list[dict[str, Any]]:
        """Per-PRO raw carrier JSON items captured in this batch."""
        return [
            {
                "search_value": pro,
                "raw": raw,
                "outcome": self.outcomes.get(pro, "captured"),
                "summary": self.summaries.get(pro, {}),
            }
            for pro, raw in self.received.items()
        ]
