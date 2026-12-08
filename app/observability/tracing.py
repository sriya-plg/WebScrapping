"""Step-by-step lifecycle tracing context manager."""
from __future__ import annotations

import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

CANONICAL_STEPS: dict[int, str] = {
    1: "start playwright driver",
    2: "launch browser",
    3: "create context",
    4: "apply stealth / patches",
    5: "new page",
    6: "attach listeners",
    7: "navigate to tracking URL",
    8: "wait for input/submit controls",
    9: "enter PROs",
    10: "click submit",
    11: "wait for API response",
    12: "parse response JSON per PRO",
    13: "close page/context/browser",
}

_NAME_TO_STEP: dict[str, int] = {v.lower(): k for k, v in CANONICAL_STEPS.items()}


class traced_step:
    """Async and sync context manager for tracing lifecycle steps with exact timing and error logging."""

    def __init__(
        self,
        step: int | str,
        name: str | None = None,
        total: int = 13,
        log_obj: logging.Logger | None = None,
        extra: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        if isinstance(step, int):
            self.step_num = step
            self.name = name or CANONICAL_STEPS.get(step, f"step_{step}")
        else:
            clean = str(step).strip()
            self.name = name or clean
            self.step_num = _NAME_TO_STEP.get(clean.lower(), 0)
        self.total = total
        self.logger = log_obj
        self.extra = dict(extra or {})
        self.extra.update(kwargs)
        self.ok_extra: dict[str, Any] = {}
        self.t0: float = 0.0

    def set_info(self, **kwargs: Any) -> None:
        """Add info to be logged on OK."""
        self.ok_extra.update(kwargs)

    def _format_extra(self, d: dict[str, Any]) -> str:
        if not d:
            return ""
        items = []
        for k, v in d.items():
            if isinstance(v, (list, tuple)):
                v_str = ",".join(str(x) for x in v)
                if len(v_str) > 60:
                    v_str = f"[{len(v)} items]"
            else:
                v_str = str(v)
            items.append(f"{k}={v_str}")
        return " | " + " ".join(items)

    def _enter(self) -> traced_step:
        self.t0 = time.monotonic()
        if self.logger is not None:
            detail = self._format_extra(self.extra)
            self.logger.info("[STEP %d/%d] %s START%s", self.step_num, self.total, self.name, detail)
        return self

    def _exit(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        elapsed_ms = (time.monotonic() - self.t0) * 1000
        if exc_type is None:
            if self.logger is not None:
                combined = dict(self.extra)
                combined.update(self.ok_extra)
                detail = self._format_extra(combined)
                self.logger.info(
                    "[STEP %d/%d] %s OK elapsed_ms=%.1f%s",
                    self.step_num,
                    self.total,
                    self.name,
                    elapsed_ms,
                    detail,
                )
            return False

        error_type = exc_type.__name__
        error_msg = str(exc_val)[:500]
        setattr(exc_val, "failed_step", self.name)
        setattr(exc_val, "failed_step_num", self.step_num)
        setattr(exc_val, "elapsed_ms", elapsed_ms)
        if self.logger is not None:
            self.logger.error(
                "[STEP %d/%d] %s FAILED elapsed_ms=%.1f error_type=%s error_message=%s",
                self.step_num,
                self.total,
                self.name,
                elapsed_ms,
                error_type,
                error_msg,
                exc_info=(exc_type, exc_val, exc_tb),
            )
        return False

    def __enter__(self) -> traced_step:
        return self._enter()

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return self._exit(exc_type, exc_val, exc_tb)

    async def __aenter__(self) -> traced_step:
        return self._enter()

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return self._exit(exc_type, exc_val, exc_tb)
