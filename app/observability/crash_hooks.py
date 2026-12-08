"""Global crash hooks and stderr teeing."""
from __future__ import annotations

import asyncio
import io
import logging
import sys
import threading

logger = logging.getLogger(__name__)


def install_exception_hooks(log_obj: logging.Logger = logger) -> None:
    """Install sys.excepthook and threading.excepthook."""

    def _sys_hook(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        log_obj.critical(
            "Uncaught sys exception: %s: %s",
            exc_type.__name__,
            exc_value,
            exc_info=(exc_type, exc_value, exc_traceback),
        )

    sys.excepthook = _sys_hook

    def _thread_hook(args):
        if issubclass(args.exc_type, KeyboardInterrupt):
            return
        log_obj.critical(
            "Uncaught thread exception in thread '%s': %s: %s",
            args.thread.name if args.thread else "unknown",
            args.exc_type.__name__,
            args.exc_value,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = _thread_hook


def setup_asyncio_exception_handler(
    loop: asyncio.AbstractEventLoop,
    log_obj: logging.Logger = logger,
) -> None:
    """Attach unhandled exception handler to an active asyncio event loop."""

    def _async_handler(_lp, context):
        msg = context.get("message", "Unhandled asyncio exception")
        exc = context.get("exception")
        log_obj.error("Asyncio unhandled exception: %s (exc=%s)", msg, exc, exc_info=exc)

    loop.set_exception_handler(_async_handler)


class StderrTee(io.TextIOBase):
    """Tee stderr stream to both original stderr and python logger."""

    def __init__(self, original_stderr, log_func):
        self.original_stderr = original_stderr
        self.log_func = log_func
        self._buffer = ""

    def write(self, s):
        try:
            self.original_stderr.write(s)
            self.original_stderr.flush()
        except Exception:
            pass

        self._buffer += s
        if "\n" in self._buffer:
            lines = self._buffer.split("\n")
            for line in lines[:-1]:
                line_str = line.strip()
                if line_str:
                    self.log_func(line_str)
            self._buffer = lines[-1]
        return len(s)

    def flush(self):
        try:
            self.original_stderr.flush()
        except Exception:
            pass
        if self._buffer.strip():
            self.log_func(self._buffer.strip())
            self._buffer = ""
