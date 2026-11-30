"""Pydantic contract and invariant builder for the TMS AddCarrierActivity API."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import JobContext, TrackingEvent, TrackingJob, TrackingResult

# Internal scrape outcomes mapped to backend mlStatus ids.
SCRAPE_OK = "ok"
SCRAPE_NOT_FOUND = "not_found"
SCRAPE_NO_RESPONSE = "no_response"
SCRAPE_MAP_FAILED = "map_failed"
SCRAPE_ERROR = "error"

# Backend contract (verified): mlStatus 2=processing, 3=success, 4=failed/not found.
DEFAULT_ML_STATUS_BY_OUTCOME: dict[str, int] = {
    SCRAPE_OK: 3,
    SCRAPE_NOT_FOUND: 4,
    SCRAPE_NO_RESPONSE: 4,
    SCRAPE_MAP_FAILED: 4,
    SCRAPE_ERROR: 4,
}


def backend_ml_status(scrape_outcome: str, overrides: dict[str, int] | None = None) -> int:
    """Resolve an internal scrape outcome to the TMS mlStatus lookup id."""
    table = {**DEFAULT_ML_STATUS_BY_OUTCOME, **(overrides or {})}
    return int(table.get(scrape_outcome, table.get(SCRAPE_ERROR, 4)))


def backend_datetime(value: datetime | str | None, *, fallback: datetime | None = None) -> str:
    """Format a datetime or ISO/time string as TMS UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    if value is None or (isinstance(value, str) and not value.strip()):
        dt = fallback or datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        # Strip numeric offset from time-only strings (e.g. '15:18:00-05:00' -> '15:18:00')
        # so local clock times are not shifted when attached to fallback date.
        match_time = re.match(r"^(\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*[+-]\d{2}:?\d{2}$", text)
        if match_time:
            text = match_time.group(1)
        if re.match(r"^\d{1,2}:\d{2}(?::\d{2})?$", text):
            if len(text) == 5:
                text = f"{text}:00"
            fb_date = (fallback or datetime.now(timezone.utc)).date()
            text = f"{fb_date.isoformat()}T{text}"
        text = text.replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            dt = fallback or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def actual_pod_datetime(value: Any) -> str | None:
    """Return UTC-formatted POD datetime only when an actual date+time timestamp exists."""
    if value in (None, ""):
        return None
    text = str(value).strip()
    if "T" not in text:
        return None
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return backend_datetime(text)


@dataclass(frozen=True, slots=True)
class ActivityContext:
    """Execution metadata supplied by the runner/publisher for one job."""

    outcome: str
    ml_start: datetime
    ml_end: datetime
    ml_status: int
    ml_log: str
    ml_error: str = ""
    summary: dict[str, Any] = field(default_factory=dict)


class CarrierActivityEvent(BaseModel):
    """Single tracking event row inside AddCarrierActivity.events."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    code: str = "EVENT"
    description: str = ""
    event_datetime: str = Field(alias="eventDateTime")
    timezone: str | None = None
    lat: float | int = 0
    long: float | int = 0
    city: str | None = None
    state: str | None = None
    airport_code: str | None = Field(default=None, alias="airportCode")

    @field_validator("code", mode="before")
    @classmethod
    def _cap_code(cls, value: Any) -> str:
        # Pegasus TMS returns HTTP 500 when event code exceeds 50 characters.
        return str(value or "EVENT")[:50]

    @field_validator("description", mode="before")
    @classmethod
    def _str_description(cls, value: Any) -> str:
        return "" if value is None else str(value)

    @field_validator("timezone", mode="before")
    @classmethod
    def _clean_timezone(cls, value: Any) -> str | None:
        if value in (None, ""):
            return None
        cleaned = str(value).strip()
        return cleaned or None

    @field_validator("lat", "long", mode="before")
    @classmethod
    def _default_coord(cls, value: Any) -> float | int:
        if value in (None, ""):
            return 0
        return float(value)

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize to the TMS JSON shape, omitting empty optional carrier-specific fields."""
        data: dict[str, Any] = {
            "code": self.code,
            "description": self.description,
            "eventDateTime": self.event_datetime,
            "lat": self.lat,
            "long": self.long,
        }
        if self.timezone is not None:
            data["timezone"] = self.timezone
        if self.city is not None:
            data["city"] = self.city
        if self.state is not None:
            data["state"] = self.state
        if self.airport_code is not None:
            data["airportCode"] = self.airport_code
        return data


class CarrierActivityPayload(BaseModel):
    """Validated AddCarrierActivity request body sent to the PLG backend."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    housebill: str = ""
    pro_number: str = Field(default="", alias="proNumber")
    carrier_code: str = Field(default="", alias="carrierCode")
    service_level: str = Field(default="", alias="serviceLevel")
    bill_to: int | str = Field(alias="billTo")
    ml_status: int = Field(default=4, alias="mlStatus")
    ml_log: str = Field(default="", alias="mlLog")
    ml_start_datetime: str = Field(alias="mlStartDateTime")
    ml_end_datetime: str = Field(alias="mlEndDateTime")
    ml_process_time: int = Field(default=0, alias="mlProcessTime")
    ml_error: str = Field(default="", alias="mlError")
    reference: str = ""
    pieces: int | None = None
    pod_name: str = Field(default="", alias="podName")
    pod_datetime: str | None = Field(default=None, alias="podDateTime")
    events: list[CarrierActivityEvent] = Field(default_factory=list)

    @field_validator("ml_log", "ml_error", mode="before")
    @classmethod
    def _cap_log_fields(cls, value: Any) -> str:
        return str(value or "")[:2000]

    @field_validator(
        "housebill", "pro_number", "carrier_code", "service_level", "reference", "pod_name",
        mode="before",
    )
    @classmethod
    def _coerce_non_null_str(cls, value: Any) -> str:
        return "" if value is None else str(value)

    @field_validator("ml_process_time", mode="before")
    @classmethod
    def _non_negative_ms(cls, value: Any) -> int:
        return max(0, int(value or 0))

    def to_wire_dict(self) -> dict[str, Any]:
        """Serialize to the exact JSON structure expected by AddCarrierActivity."""
        return {
            "housebill": self.housebill,
            "proNumber": self.pro_number,
            "carrierCode": self.carrier_code,
            "serviceLevel": self.service_level,
            "billTo": self.bill_to,
            "mlStatus": self.ml_status,
            "mlLog": self.ml_log,
            "mlStartDateTime": self.ml_start_datetime,
            "mlEndDateTime": self.ml_end_datetime,
            "mlProcessTime": self.ml_process_time,
            "mlError": self.ml_error,
            "reference": self.reference,
            "pieces": self.pieces,
            "podName": self.pod_name,
            "podDateTime": self.pod_datetime,
            "events": [event.to_wire_dict() for event in self.events],
        }


def _resolve_pod(result: TrackingResult | None, *, source_only: bool = False) -> tuple[str, str]:
    if result is None:
        return "", ""
    pod_name = (result.pod_name or "").strip()
    pod_dt = (result.pod_datetime or "").strip()
    if result.delivered and not source_only:
        if not pod_dt:
            pod_dt = result.delivery_date or result.scraped_at or ""
        if not pod_name:
            for event in reversed(result.events):
                if event.description:
                    pod_name = event.description[:256]
                    if not pod_dt and event.timestamp:
                        pod_dt = event.timestamp
                    break
    return pod_name, pod_dt


def _build_event(
    event: TrackingEvent,
    *,
    fallback_dt: datetime,
    scraped_at: str,
    preserve_offsets: bool,
    include_city_state: bool,
    include_airport_code: bool,
) -> CarrierActivityEvent:
    event_time = event.timestamp or scraped_at
    if preserve_offsets and isinstance(event_time, str) and event_time.strip():
        formatted_time = event_time
    else:
        formatted_time = backend_datetime(event_time, fallback=fallback_dt)
    return CarrierActivityEvent(
        code=event.code or event.status or "EVENT",
        description=event.description or "",
        eventDateTime=formatted_time,
        timezone=event.timezone,
        lat=event.lat if event.lat is not None else 0,
        long=event.long if event.long is not None else 0,
        city=event.city if include_city_state else None,
        state=event.state if include_city_state else None,
        airportCode=(event.airport_code or event.location) if include_airport_code else None,
    )


def build_activity_payload(
    job: TrackingJob,
    result: TrackingResult | None,
    ctx: ActivityContext,
    *,
    preserve_event_offsets: bool = False,
    preserve_pod_datetime: bool = False,
    pod_datetime_source_only: bool = False,
    include_city_state: bool = False,
    include_airport_code: bool = False,
) -> CarrierActivityPayload:
    """Build a validated CarrierActivityPayload while enforcing all TMS identity invariants."""
    job_ctx = JobContext.from_carrier_config(job.carrier)
    bill_to: int | str = job_ctx.bill_to
    try:
        bill_to = int(job_ctx.bill_to)
    except (TypeError, ValueError):
        pass

    pod_name, raw_pod_dt = _resolve_pod(result, source_only=pod_datetime_source_only)
    if preserve_pod_datetime:
        pod_datetime: str | None = raw_pod_dt or ""
    elif pod_datetime_source_only:
        pod_datetime = actual_pod_datetime(raw_pod_dt)
    else:
        pod_datetime = backend_datetime(raw_pod_dt or None, fallback=ctx.ml_end)

    events = [
        _build_event(
            event,
            fallback_dt=ctx.ml_end,
            scraped_at=result.scraped_at,
            preserve_offsets=preserve_event_offsets,
            include_city_state=include_city_state,
            include_airport_code=include_airport_code,
        )
        for event in (result.events if result else [])
    ]

    process_ms = max(0, int((ctx.ml_end - ctx.ml_start).total_seconds() * 1000))
    return CarrierActivityPayload(
        housebill=str(job.shipment.housebill or ""),
        proNumber=str(job.shipment.pro_number or job.search_value or ""),
        carrierCode=str(job.carrier.carrier_code or ""),
        serviceLevel=(result.service_level if result else None) or "",
        billTo=bill_to,
        mlStatus=ctx.ml_status,
        mlLog=ctx.ml_log,
        mlStartDateTime=backend_datetime(ctx.ml_start),
        mlEndDateTime=backend_datetime(ctx.ml_end),
        mlProcessTime=process_ms,
        mlError=ctx.ml_error,
        reference=(result.reference if result else job.search_value) or "",
        pieces=result.pieces if result else None,
        podName=pod_name,
        podDateTime=pod_datetime,
        events=events,
    )
