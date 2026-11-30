"""Browser provider factory: Playwright (+stealth) and Patchright."""
from __future__ import annotations

from app.browser.base import BrowserConfig, BrowserProvider


def make_provider(cfg: BrowserConfig, state_dir: str) -> BrowserProvider:
    """Create the Playwright or Patchright provider requested by a carrier."""
    if cfg.engine == "playwright_stealth":
        from app.browser.playwright_provider import PlaywrightProvider

        return PlaywrightProvider(cfg, state_dir, engine="playwright", stealth=True)
    if cfg.engine == "patchright":
        from app.browser.playwright_provider import PlaywrightProvider

        return PlaywrightProvider(cfg, state_dir, engine="patchright", stealth=False)
    raise ValueError(f"unsupported browser engine {cfg.engine!r}; use playwright_stealth or patchright")
