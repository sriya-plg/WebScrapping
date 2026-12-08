"""Pure parsing, datetime, timezone, PRO normalization, and status helpers.

These utilities have zero I/O and no carrier-specific workflow logic. Each carrier
mapper imports only the helpers it needs.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_TIME_WITH_OFFSET_RX = re.compile(
    r"^(\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)\s*[+-]\d{2}:?\d{2}$"
)

_TZ_ABBREV = {
    "ET": "America/New_York",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "CT": "America/Chicago",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "MT": "America/Denver",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "PT": "America/Los_Angeles",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
}

_US_STANDARD_OFFSET_HOURS = {
    "America/New_York": -5,
    "America/Chicago": -6,
    "America/Denver": -7,
    "America/Los_Angeles": -8,
}


def strip_time_offset(value: Any) -> Any:
    """Strip numeric timezone offset from time-only strings (e.g. '15:18:00-05:00' -> '15:18:00')."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    match = _TIME_WITH_OFFSET_RX.match(text)
    return match.group(1) if match else value


def get_path(obj: Any, path: str, default: Any = None, *, strip_offset: bool = True) -> Any:
    """Resolve dotted JSON path with `|` alternatives and numeric list indexes."""
    for alt in path.split("|"):
        cur, ok = obj, True
        for part in alt.strip().split("."):
            if isinstance(cur, dict) and "data" in cur and len(cur) == 1 and part.strip("[]").isdigit():
                cur = cur["data"]
            if isinstance(cur, list):
                try:
                    cur = cur[int(part.strip("[]"))]
                except (ValueError, IndexError):
                    ok = False
                    break
            elif isinstance(cur, dict) and part in cur:
                cur = cur[part]
            elif isinstance(cur, dict) and part.strip("[]").isdigit() and int(part.strip("[]")) == 0:
                continue
            else:
                ok = False
                break
        if ok and cur not in (None, "", []):
            return strip_time_offset(cur) if strip_offset and isinstance(cur, str) else cur
    return default


def path_values(obj: Any, path: str) -> list[Any]:
    """Resolve dotted JSON paths with numeric indexes and []/[*] list expansion."""
    cleaned = path.removeprefix("$").lstrip(".")
    tokens = re.findall(r"[^.\[\]]+|\[\d+\]|\[\*\]|\[\]", cleaned)
    current = [obj]
    for token in tokens:
        following: list[Any] = []
        if token in ("[]", "[*]"):
            following.extend(child for value in current if isinstance(value, list) for child in value)
        elif token.startswith("["):
            index = int(token[1:-1])
            following.extend(
                value[index] for value in current if isinstance(value, list) and index < len(value)
            )
        elif token.isdigit():
            index = int(token)
            following.extend(
                value[index] for value in current if isinstance(value, list) and index < len(value)
            )
        else:
            for value in current:
                if isinstance(value, dict) and token in value:
                    following.append(value[token])
                elif isinstance(value, list):
                    following.extend(
                        child[token] for child in value if isinstance(child, dict) and token in child
                    )
        current = following
    return current


def path_values_any(obj: Any, path: str) -> list[Any]:
    """Like path_values(), trying each `|`-separated alternative."""
    found: list[Any] = []
    for alt in str(path or "").split("|"):
        alt = alt.strip()
        if alt:
            found.extend(path_values(obj, alt))
    return found


def parse_loose_datetime(value: Any) -> str | None:
    """Parse common carrier date/time formats (ISO, 12-hour am/pm, MM/DD/YYYY) into ISO-8601."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.replace(microsecond=0).isoformat()
    text = re.sub(r"\s+", " ", str(value).strip())
    if not text:
        return None
    text = strip_time_offset(text)
    text = text.rstrip("T").strip()
    text = text.replace("Z", "")
    text = re.sub(r"\b([ap])\.?m\.?\b", lambda m: m.group(1).upper() + "M", text, flags=re.I)
    for fmt in (
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %I:%M %p",
        "%Y-%m-%d %I:%M%p",
        "%Y-%m-%d",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y %H:%M",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y %I:%M%p",
        "%m/%d/%Y",
    ):
        try:
            return datetime.strptime(text, fmt).isoformat()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).replace(microsecond=0).isoformat()
    except ValueError:
        return text


def _nth_sunday(year: int, month: int, nth: int) -> datetime:
    first = datetime(year, month, 1)
    first_sunday = 1 + (6 - first.weekday()) % 7
    return datetime(year, month, first_sunday + 7 * (nth - 1))


def _us_zone_fallback(zone_name: str, naive: datetime) -> timezone:
    """US DST fallback when system tzdata is unavailable."""
    standard = _US_STANDARD_OFFSET_HOURS[zone_name]
    start = _nth_sunday(naive.year, 3, 2).replace(hour=2)
    end = _nth_sunday(naive.year, 11, 1).replace(hour=2)
    offset = standard + 1 if start <= naive < end else standard
    return timezone(timedelta(hours=offset))


def _zone_for(zone_name: str, naive: datetime):
    try:
        return ZoneInfo(zone_name)
    except ZoneInfoNotFoundError:
        return _us_zone_fallback(zone_name, naive)


def apply_us_zone_abbrev(value: str | None, label: str | None) -> str | None:
    """Attach a US timezone offset (ET/CT/MT/PT) to a naive ISO timestamp."""
    if value in (None, ""):
        return value
    zone_name = _TZ_ABBREV.get(str(label or "").strip().upper())
    if not zone_name:
        return value
    parsed = parse_loose_datetime(value) or str(value)
    try:
        dt = datetime.fromisoformat(parsed)
    except ValueError:
        return value
    if dt.tzinfo is not None:
        return parsed
    return dt.replace(tzinfo=_zone_for(zone_name, dt)).isoformat()


def iso_offset_label(iso_timestamp: str | None) -> str | None:
    """Extract `+/-HH:MM` offset string from an offset-aware ISO timestamp."""
    if not iso_timestamp:
        return None
    try:
        offset = datetime.fromisoformat(iso_timestamp).utcoffset()
    except ValueError:
        return None
    if offset is None:
        return None
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    return f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def status_from_text(text: str | None, status_map: dict[str, str] | None = None) -> str:
    """Normalize a raw carrier status string into a canonical status code."""
    if not text:
        return "UNKNOWN"
    lowered = text.strip().lower()
    lowmap = {k.strip().lower(): v for k, v in (status_map or {}).items()}
    if lowered in lowmap:
        return lowmap[lowered]
    for key, canonical in lowmap.items():
        if key and key in lowered:
            return canonical
    if re.search(r"out for deliver|on vehicle for deliver|with driver", lowered):
        return "OUT_FOR_DELIVERY"
    if re.search(r"\bdeliver(ed|y complete)", lowered) and not re.search(
        r"attempt|schedul|appointment|not deliver", lowered
    ):
        return "DELIVERED"
    if re.search(r"exception|delay|attempt|refus|damag|missed|on hold|claim", lowered):
        return "EXCEPTION"
    if re.search(r"in[- ]?transit|departed|arrived|linehaul|en ?route|terminal|dispatch", lowered):
        return "IN_TRANSIT"
    if re.search(r"pick(ed)?[- ]?up|picked", lowered):
        return "PICKED_UP"
    if re.search(r"book|created|label|manifest|pending", lowered):
        return "BOOKED"
    return "UNKNOWN"


def pro_digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def clean_pro(
    value: Any,
    *,
    strip_spaces_dashes: bool = True,
    strip_leading_zeros: bool = False,
    max_digits: int | None = None,
) -> str:
    """Normalize a PRO number for correlation or form entry."""
    cleaned = str(value or "").strip()
    if strip_spaces_dashes:
        cleaned = re.sub(r"[\s-]+", "", cleaned)
    digits = pro_digits(cleaned)
    if max_digits and digits.isdigit() and len(digits) >= max_digits:
        return digits[:max_digits]
    if strip_leading_zeros:
        cleaned = cleaned.lstrip("0") or "0"
    return cleaned


def first_non_empty(*values: Any) -> Any:
    """Return the first value that is not None, empty string, or empty list."""
    for value in values:
        if value not in (None, "", []):
            return value
    return None


def compose_city_state(city: Any, state: Any) -> str | None:
    """Format non-empty city and state fields as ``'City, ST'``."""
    parts = [str(part).strip() for part in (city, state) if part not in (None, "") and str(part).strip()]
    return ", ".join(parts) if parts else None


def compose_date_time(date_val: Any, time_val: Any) -> str | None:
    """Join separate date and time fields and normalize via ``parse_loose_datetime``."""
    parts = [str(part).strip() for part in (date_val, time_val) if part not in (None, "") and str(part).strip()]
    if not parts:
        return None
    joined = " ".join(parts)
    return parse_loose_datetime(joined) or joined


def infer_status_from_events(events: list[Any], status_map: dict[str, str] | None = None) -> str:
    """Infer the first non-UNKNOWN canonical status from an ordered list of TrackingEvent items."""
    for event in events:
        candidate = status_from_text(
            getattr(event, "status", None) or getattr(event, "description", None),
            status_map,
        )
        if candidate != "UNKNOWN":
            return candidate
    return "UNKNOWN"
