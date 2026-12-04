"""Environment / ``.env`` driven TryPallet carrier activation and dynamic mapping.

Allows enabling, disabling, or adding TryPallet carrier codes strictly via
environment variables or ``.env`` without modifying Python source code:

- ``TRYPALLET_ENABLED_CARRIERS``:
    - Unset / empty / ``ALL`` / ``*``: enable all built-in + configured TryPallet carriers
      (default: ``AIRP-EUF``, ``AIRP-LMT``, ``BATO-BTR``, ``EAST-BDL``, ``SPEC-MCO``).
    - ``NONE`` / ``OFF`` / ``FALSE`` / ``0``: disable all TryPallet carriers
      (existing non-TryPallet carriers like ``ESTES``, ``FORWARDAIR``, ``SAIA`` stay untouched).
    - Comma-separated carrier codes (e.g. ``SPEC-MCO,BATO-BTR,AIRP-LMT,AIRP-EUF,EAST-BDL``
      or a subset like ``SPEC-MCO,EAST-BDL``): enable only the listed TryPallet carriers.
      New suffixed codes whose prefix matches a built-in TryPallet carrier
      (e.g. ``SPEC-CLT``, ``AIRP-LAX``) are automatically bound to that carrier's TryPallet company.

- ``TRYPALLET_CARRIERS`` (optional):
    - Comma or semicolon separated ``CODE=TARGET`` mappings to add or remap TryPallet
      carrier codes without code changes.
    - ``TARGET`` may be a built-in template (``SPEC``, ``AIRP``, ``EAST``, ``BATO``),
      a TryPallet company UUID, a 4-letter SCAC, or a TryPallet company name / prefix.
    - Example:
      ``TRYPALLET_CARRIERS=SPEC-MCO=SPEC,SPEC-CLT=SPEC,VICT-DFW=Victory Final Mile``
"""
from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from app.carriers.trypallet.auth import _default_dotenv_paths, _parse_dotenv_file
from app.carriers.trypallet.base import BaseTryPalletCarrier
from app.carriers.trypallet.config import TryPalletCarrierDefinition

logger = logging.getLogger(__name__)

_UUID_RX = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_SCAC_RX = re.compile(r"^[A-Za-z]{2,4}$")
_CLASS_IDENT_RX = re.compile(r"[^A-Za-z0-9]+")
_DISABLE_TOKENS = {"NONE", "OFF", "FALSE", "0"}
_ALL_TOKENS = {"ALL", "*"}


def _read_env_value(
    key: str,
    *,
    env: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
) -> str | None:
    """Read ``key`` from ``env`` / ``os.environ`` first, falling back to ``.env``."""
    env_map = os.environ if env is None else env
    if key in env_map:
        return env_map.get(key)

    paths: list[Path]
    if env_file is not None:
        paths = [Path(env_file)]
    elif env is not None:
        # When an explicit ``env`` mapping is passed without ``env_file`` (e.g. unit tests),
        # do not silently read the workspace ``.env`` file.
        return None
    else:
        paths = _default_dotenv_paths()

    for path in paths:
        parsed = _parse_dotenv_file(path)
        if key in parsed:
            return parsed[key]
    return None


def _split_entries(raw: str | None) -> list[str]:
    if raw is None:
        return []
    return [part.strip() for part in re.split(r"[,;\n]+", raw) if part.strip()]


def _normalize_code(value: str) -> str:
    return value.strip().upper()


def _builtin_trypallet_classes() -> tuple[type[BaseTryPalletCarrier], ...]:
    from app.carriers.airp import AirpEufCarrier, AirpLmtCarrier
    from app.carriers.bato import BatoCarrier
    from app.carriers.east import EastCarrier
    from app.carriers.spec import SpecCarrier

    return (
        AirpEufCarrier,
        AirpLmtCarrier,
        BatoCarrier,
        EastCarrier,
        SpecCarrier,
    )


def _builtin_templates() -> dict[str, type[BaseTryPalletCarrier]]:
    """Map template keys (short prefix, code, SCAC, UUID, company name) to carrier classes."""
    from app.carriers.airp import AirpLmtCarrier
    from app.carriers.bato import BatoCarrier
    from app.carriers.east import EastCarrier
    from app.carriers.spec import SpecCarrier

    templates: dict[str, type[BaseTryPalletCarrier]] = {}
    for cls in (AirpLmtCarrier, BatoCarrier, EastCarrier, SpecCarrier):
        defn = cls.definition
        for key in (
            defn.code,
            defn.company_name_prefix,
            defn.scac,
            defn.company_uuid,
            defn.company_name,
            *defn.aliases,
        ):
            cleaned = str(key or "").strip().upper()
            if cleaned and cleaned not in templates:
                templates[cleaned] = cls
    return templates


def _make_dynamic_class(
    code: str,
    target: str,
    templates: Mapping[str, type[BaseTryPalletCarrier]],
) -> type[BaseTryPalletCarrier]:
    normalized_code = _normalize_code(code)
    cleaned_target = target.strip()
    target_key = cleaned_target.upper()

    template_cls = templates.get(target_key)
    if template_cls is None:
        prefix = re.split(r"[-_\s]+", target_key, maxsplit=1)[0]
        template_cls = templates.get(prefix)

    safe_cls_name = "TryPallet" + "".join(
        part.capitalize() for part in _CLASS_IDENT_RX.split(normalized_code) if part
    ) + "Carrier"

    if template_cls is not None:
        base_defn = template_cls.definition
        new_defn = base_defn.model_copy(
            update={
                "code": normalized_code,
                "name": f"{base_defn.company_name} ({normalized_code})",
                "aliases": (),
            }
        )
        return type(safe_cls_name, (template_cls,), {"definition": new_defn})

    # Arbitrary TryPallet company (UUID, SCAC, or company name / prefix).
    company_uuid = cleaned_target if _UUID_RX.match(cleaned_target) else ""
    scac = target_key if (not company_uuid and _SCAC_RX.match(cleaned_target)) else ""
    company_name = "" if (company_uuid or scac) else cleaned_target
    code_prefix = re.split(r"[-_\s]+", normalized_code, maxsplit=1)[0]
    company_prefix = (
        company_name
        if company_name
        else (scac or code_prefix)
    )
    display_name = company_name or f"TryPallet {normalized_code}"

    new_defn = TryPalletCarrierDefinition(
        code=normalized_code,
        name=display_name,
        aliases=(),
        company_uuid=company_uuid,
        company_name=company_name,
        company_name_prefix=company_prefix,
        scac=scac,
        default_timezone="America/New_York",
    )
    return type(safe_cls_name, (BaseTryPalletCarrier,), {"definition": new_defn})


def _strip_colliding_aliases(
    classes: Sequence[type[BaseTryPalletCarrier]],
) -> tuple[type[BaseTryPalletCarrier], ...]:
    """Ensure no alias on one class collides with another class's primary code or alias."""
    primary_codes = {_normalize_code(cls.definition.code) for cls in classes}
    seen_keys: set[str] = set(primary_codes)
    result: list[type[BaseTryPalletCarrier]] = []

    for cls in classes:
        defn = cls.definition
        own_code = _normalize_code(defn.code)
        kept_aliases: list[str] = []
        changed = False
        for alias in defn.aliases:
            key = _normalize_code(alias)
            if not key or key == own_code or key in seen_keys:
                changed = True
                continue
            seen_keys.add(key)
            kept_aliases.append(alias)
        if changed:
            updated_defn = defn.model_copy(update={"aliases": tuple(kept_aliases)})
            cls = type(cls.__name__, (cls,), {"definition": updated_defn})
        result.append(cls)
    return tuple(result)


def load_trypallet_carriers(
    *,
    env: Mapping[str, str] | None = None,
    env_file: str | Path | None = None,
) -> tuple[type[BaseTryPalletCarrier], ...]:
    """Return enabled TryPallet carrier classes resolved from built-ins + ``.env`` config."""
    builtins = list(_builtin_trypallet_classes())
    templates = _builtin_templates()

    by_code: dict[str, type[BaseTryPalletCarrier]] = {
        _normalize_code(cls.definition.code): cls for cls in builtins
    }
    ordered_codes: list[str] = [_normalize_code(cls.definition.code) for cls in builtins]

    # 1. Process explicit TRYPALLET_CARRIERS=CODE=TARGET additions/overrides.
    raw_custom = _read_env_value("TRYPALLET_CARRIERS", env=env, env_file=env_file)
    for entry in _split_entries(raw_custom):
        if "=" not in entry:
            logger.warning("Ignoring malformed TRYPALLET_CARRIERS entry (expected CODE=TARGET): %r", entry)
            continue
        raw_code, raw_target = entry.split("=", 1)
        code = _normalize_code(raw_code)
        target = raw_target.strip()
        if not code or not target:
            continue

        existing = by_code.get(code)
        if existing is not None:
            # Keep built-in class if target points to the same company; otherwise remap.
            existing_keys = {
                _normalize_code(existing.definition.code),
                _normalize_code(existing.definition.company_name_prefix),
                _normalize_code(existing.definition.scac),
                _normalize_code(existing.definition.company_uuid),
                _normalize_code(existing.definition.company_name),
                *(_normalize_code(a) for a in existing.definition.aliases),
            }
            if target.upper() in existing_keys:
                continue

        dyn_cls = _make_dynamic_class(code, target, templates)
        by_code[code] = dyn_cls
        if code not in ordered_codes:
            ordered_codes.append(code)

    # 2. Apply TRYPALLET_ENABLED_CARRIERS filter (if configured).
    raw_enabled = _read_env_value("TRYPALLET_ENABLED_CARRIERS", env=env, env_file=env_file)
    if raw_enabled is None or not raw_enabled.strip():
        return _strip_colliding_aliases([by_code[c] for c in ordered_codes])

    tokens = [_normalize_code(tok) for tok in _split_entries(raw_enabled)]
    if not tokens or any(tok in _ALL_TOKENS for tok in tokens):
        return _strip_colliding_aliases([by_code[c] for c in ordered_codes])
    if len(tokens) == 1 and tokens[0] in _DISABLE_TOKENS:
        return ()

    # Build lookup by exact code and alias.
    alias_to_code: dict[str, str] = {}
    for code in ordered_codes:
        cls = by_code[code]
        for alias in cls.definition.aliases:
            alias_key = _normalize_code(alias)
            if alias_key and alias_key not in alias_to_code:
                alias_to_code[alias_key] = code

    selected: list[type[BaseTryPalletCarrier]] = []
    selected_codes: set[str] = set()
    for token in tokens:
        if token in _DISABLE_TOKENS:
            continue
        matched_code = token if token in by_code else alias_to_code.get(token)
        if matched_code is not None:
            if matched_code not in selected_codes:
                selected_codes.add(matched_code)
                selected.append(by_code[matched_code])
            continue

        # Auto-bind new suffixed codes (e.g. SPEC-CLT, AIRP-LAX) matching a built-in prefix.
        prefix = re.split(r"[-_\s]+", token, maxsplit=1)[0]
        if prefix in templates:
            dyn_cls = _make_dynamic_class(token, prefix, templates)
            if token not in selected_codes:
                selected_codes.add(token)
                selected.append(dyn_cls)
            continue

        logger.warning(
            "Unknown carrier code %r in TRYPALLET_ENABLED_CARRIERS; "
            "define it via TRYPALLET_CARRIERS=%s=<company_uuid_or_name>",
            token,
            token,
        )

    return _strip_colliding_aliases(selected)


__all__ = ["load_trypallet_carriers"]
