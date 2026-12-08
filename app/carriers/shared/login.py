"""Shared carrier portal login orchestration.

Handles decrypted backend credentials (email/username + password), form auto-discovery
or optional selector overrides, multi-step/modal login, MFA and invalid-credential detection,
session state persistence, and post-login tracking page verification.
Never logs credentials or secret values.
"""
from __future__ import annotations

import asyncio
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, SecretStr

from app.browser.base import BrowserSession
from app.exceptions import ChallengeError


class LoginError(RuntimeError):
    """Base error for shared carrier login failures."""


class LoginCredentialsMissingError(LoginError):
    """Login is required but username/email or password was not provided."""


class LoginFailedError(LoginError):
    """Authentication failed due to invalid credentials, rejected form, or timeout."""


class MFAChallengeError(LoginError):
    """Two-factor authentication or one-time code challenge presented."""


class SessionExpiredError(LoginError):
    """Tracking input could not be accessed after completing login."""


DEFAULT_MFA_MARKERS: tuple[str, ...] = (
    "verification code",
    "two-factor",
    "one-time password",
    "mfa",
    "security code",
    "authenticator code",
    "enter code",
)

DEFAULT_FAILURE_MARKERS: tuple[str, ...] = (
    "invalid username",
    "invalid email",
    "invalid password",
    "invalid credentials",
    "login failed",
    "incorrect username",
    "incorrect password",
    "authentication failed",
    "account locked",
)


class LoginConfig(BaseModel):
    """Optional declarative login hints; shared across all carriers."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    required: bool = False
    login_url: str | None = None
    open_selector: str | None = None
    username_selector: str | None = None
    password_selector: str | None = None
    submit_selector: str | None = None
    success_selector: str | None = None
    mfa_markers: tuple[str, ...] = DEFAULT_MFA_MARKERS
    failure_markers: tuple[str, ...] = DEFAULT_FAILURE_MARKERS
    timeout_s: float = 25.0


def _secret_value(value: str | SecretStr | None) -> str:
    if value is None:
        return ""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    return str(value)


async def _body_contains_any(session: BrowserSession, markers: Sequence[str]) -> str | None:
    for marker in markers:
        try:
            found = await session.evaluate(
                f"() => document.body && document.body.innerText.toLowerCase().includes({marker.lower()!r})"
            )
        except Exception:
            found = False
        if found:
            return marker
    return None


async def _resolve_login_controls(
    session: BrowserSession,
    cfg: LoginConfig,
) -> tuple[str | None, str | None, str | None]:
    user_sel = cfg.username_selector
    pass_sel = cfg.password_selector
    submit_sel = cfg.submit_selector

    if cfg.open_selector:
        try:
            if await session.is_visible(cfg.open_selector):
                await session.click(cfg.open_selector)
                await asyncio.sleep(0.5)
        except Exception:
            pass

    if not (user_sel and pass_sel and submit_sel):
        discovered = await session.discover_login_form() or {}
        if not discovered.get("password") and not discovered.get("username") and discovered.get("open"):
            try:
                await session.click(discovered["open"])
                await asyncio.sleep(0.6)
                discovered = await session.discover_login_form() or {}
            except Exception:
                pass

        user_sel = user_sel or discovered.get("username")
        pass_sel = pass_sel or discovered.get("password")
        submit_sel = submit_sel or discovered.get("submit")

    return user_sel, pass_sel, submit_sel


async def ensure_logged_in(
    session: BrowserSession,
    *,
    carrier_code: str,
    user_name: str | None,
    password: str | SecretStr | None,
    tracking_url: str | None = None,
    login_config: LoginConfig | None = None,
    block_markers: list[str] | None = None,
    input_selector: str | None = None,
    response_timeout_s: float = 30.0,
) -> bool:
    """Authenticate in the shared browser session when backend credentials are provided.

    Returns ``True`` if a login submission was performed, ``False`` if skipped/already logged in.
    """
    cfg = login_config or LoginConfig()
    if cfg.enabled is False:
        return False

    user_val = (user_name or "").strip()
    pwd_val = _secret_value(password)
    if not user_val or not pwd_val:
        if cfg.required:
            raise LoginCredentialsMissingError(
                f"Login required for {carrier_code} but backend credentials are missing"
            )
        return False

    if cfg.success_selector and await session.is_visible(cfg.success_selector):
        return False

    if input_selector and await session.is_visible(input_selector):
        login_visible = bool(
            (cfg.username_selector and await session.is_visible(cfg.username_selector))
            or (cfg.password_selector and await session.is_visible(cfg.password_selector))
        )
        if not login_visible:
            return False

    if cfg.login_url:
        current = session.current_url() or ""
        if current.split("?")[0].rstrip("/") != cfg.login_url.split("?")[0].rstrip("/"):
            await session.goto(cfg.login_url)

    if await session.looks_blocked(block_markers):
        raise ChallengeError(f"Bot challenge detected before login for {carrier_code}")

    # Wait briefly for either an authenticated control or the login form (handles SPA redirects).
    if cfg.username_selector or cfg.password_selector:
        auth_probe = cfg.success_selector or input_selector
        probe_deadline = asyncio.get_running_loop().time() + min(6.0, cfg.timeout_s)
        while asyncio.get_running_loop().time() < probe_deadline:
            if auth_probe and await session.is_visible(auth_probe):
                login_visible = bool(
                    (cfg.username_selector and await session.is_visible(cfg.username_selector))
                    or (cfg.password_selector and await session.is_visible(cfg.password_selector))
                )
                if not login_visible:
                    return False
            if (cfg.username_selector and await session.is_visible(cfg.username_selector)) or (
                cfg.password_selector and await session.is_visible(cfg.password_selector)
            ):
                break
            await asyncio.sleep(0.25)

    user_sel, pass_sel, submit_sel = await _resolve_login_controls(session, cfg)
    if not user_sel and not pass_sel:
        if cfg.required and cfg.enabled:
            raise LoginFailedError(f"Login form was not found for {carrier_code}")
        return False

    if user_sel and not await session.wait_for_selector(user_sel, timeout_s=min(20.0, response_timeout_s)):
        if await session.looks_blocked(block_markers):
            raise ChallengeError(f"Bot challenge detected on login page for {carrier_code}")
        raise LoginFailedError(f"Login username field ({user_sel}) not found for {carrier_code}")

    if user_sel:
        await session.fill(user_sel, user_val, human=False)

    # Support two-step flows (email -> Next/Continue -> password) as well as single-screen forms.
    if not pass_sel or not await session.is_visible(pass_sel):
        if submit_sel:
            await session.click(submit_sel)
        elif user_sel:
            await session.press(user_sel, "Enter")
        await asyncio.sleep(0.8)
        if not pass_sel:
            discovered = await session.discover_login_form() or {}
            pass_sel = discovered.get("password")
            submit_sel = discovered.get("submit") or submit_sel

    if not pass_sel or not await session.wait_for_selector(pass_sel, timeout_s=min(15.0, response_timeout_s)):
        if await session.looks_blocked(block_markers):
            raise ChallengeError(f"Bot challenge detected during login for {carrier_code}")
        raise LoginFailedError(f"Login password field not found for {carrier_code}")

    await session.fill(pass_sel, pwd_val, human=False)
    if submit_sel:
        await session.click(submit_sel)
    else:
        await session.press(pass_sel, "Enter")

    deadline = asyncio.get_running_loop().time() + cfg.timeout_s
    has_verified_success = bool(cfg.success_selector and "TODO" not in cfg.success_selector.upper())
    login_confirmed = False

    while asyncio.get_running_loop().time() < deadline:
        if await session.looks_blocked(block_markers):
            raise ChallengeError(f"Bot challenge detected during login for {carrier_code}")

        if await _body_contains_any(session, cfg.failure_markers):
            raise LoginFailedError(f"Authentication failed for {carrier_code}: invalid credentials")

        if await _body_contains_any(session, cfg.mfa_markers):
            raise MFAChallengeError(
                f"MFA challenge presented for {carrier_code} (manual intervention required)"
            )

        if has_verified_success and cfg.success_selector:
            if await session.is_visible(cfg.success_selector):
                login_confirmed = True
                break
        else:
            if not await session.is_visible(pass_sel):
                login_confirmed = True
                break

        await asyncio.sleep(0.4)

    if not login_confirmed:
        raise LoginFailedError(
            f"Carrier {carrier_code} login did not complete within {cfg.timeout_s}s"
        )

    await session.save_state()

    if tracking_url:
        already_ready = bool(
            input_selector
            and await session.wait_for_selector(input_selector, timeout_s=min(8.0, response_timeout_s))
        )
        current = (session.current_url() or "").split("?")[0].rstrip("/")
        target = tracking_url.split("?")[0].rstrip("/")
        if not already_ready and current != target:
            await session.goto(tracking_url)
            if await session.looks_blocked(block_markers):
                raise ChallengeError(f"Bot challenge detected navigating to tracking page for {carrier_code}")
            if input_selector and not await session.wait_for_selector(
                input_selector, timeout_s=response_timeout_s
            ):
                raise SessionExpiredError(
                    f"Tracking input ({input_selector}) unavailable after login for {carrier_code}"
                )
    return True
