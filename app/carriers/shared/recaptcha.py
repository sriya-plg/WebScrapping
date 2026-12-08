"""Opt-in reCAPTCHA checkbox and headed human-assisted verification helper."""
from __future__ import annotations

import asyncio
import os

from app.browser.base import BrowserSession
from app.browser.session_utils import resolve_headless
from app.exceptions import ChallengeError


async def handle_recaptcha(
    session: BrowserSession,
    *,
    carrier_code: str,
    headless_default: bool,
    assist_wait_s: float = 60.0,
) -> None:
    """Click the reCAPTCHA checkbox if visible; wait for human assist when headed, else raise ChallengeError."""
    anchor_frame = 'iframe[title="reCAPTCHA"]:visible'
    checkbox = "#recaptcha-anchor"
    checked_selector = "#recaptcha-anchor[aria-checked='true']"

    try:
        page = getattr(session, "page", None)
        if page is not None:
            has_recaptcha = await page.frame_locator(anchor_frame).locator(checkbox).is_visible()
        else:
            has_recaptcha = await session.is_visible(checkbox, frame=anchor_frame)
    except Exception:
        has_recaptcha = False

    if not has_recaptcha:
        return

    try:
        if page is not None:
            if await page.frame_locator(anchor_frame).locator(checked_selector).is_visible():
                return
        elif await session.is_visible(checked_selector, frame=anchor_frame):
            return
    except Exception:
        pass

    try:
        if page is not None:
            await page.frame_locator(anchor_frame).locator(checkbox).click(timeout=5000)
        else:
            await session.click(checkbox, frame=anchor_frame)
    except Exception:
        return

    deadline = asyncio.get_running_loop().time() + 10.0
    while asyncio.get_running_loop().time() < deadline:
        try:
            if page is not None:
                if await page.frame_locator(anchor_frame).locator(checked_selector).is_visible():
                    await asyncio.sleep(0.5)
                    return
            elif await session.is_visible(checked_selector, frame=anchor_frame):
                await asyncio.sleep(0.5)
                return

            challenge = bool(
                await session.evaluate(
                    """() => {
                        const bframes = Array.from(document.querySelectorAll(
                            'iframe[src*="recaptcha/api2/bframe"], iframe[title*="recaptcha challenge"]'
                        ));
                        for (const bf of bframes) {
                            const rect = bf.getBoundingClientRect();
                            const style = window.getComputedStyle(bf);
                            if (rect.width > 200 && rect.height > 200 && rect.top > 0
                                && style.visibility === 'visible' && style.display !== 'none') {
                                return true;
                            }
                        }
                        return false;
                    }"""
                )
            )
            if challenge:
                actual_headless = resolve_headless(headless_default)
                is_headed = not actual_headless
                assist_mode = is_headed or os.environ.get("SCRAPER_ASSIST", "").lower() in (
                    "1",
                    "true",
                    "yes",
                )
                if assist_mode:
                    assist_deadline = asyncio.get_running_loop().time() + assist_wait_s
                    while asyncio.get_running_loop().time() < assist_deadline:
                        await asyncio.sleep(0.5)
                        verified = False
                        if page is not None:
                            try:
                                verified = (
                                    await page.frame_locator(anchor_frame)
                                    .locator(checked_selector)
                                    .is_visible()
                                )
                            except Exception:
                                pass
                        elif await session.is_visible(checked_selector, frame=anchor_frame):
                            verified = True
                        if not verified:
                            token = await session.evaluate(
                                """() => {
                                    const el = document.querySelector('#g-recaptcha-response')
                                        || document.querySelector('#g-recaptcha-response-1');
                                    return el && el.value ? el.value : '';
                                }"""
                            )
                            verified = bool(token)
                        if verified:
                            await session.save_state()
                            await asyncio.sleep(0.5)
                            return

                    err = ChallengeError("reCAPTCHA image challenge timed out waiting for human intervention")
                    setattr(err, "failed_step", "recaptcha_challenge")
                    raise err

                err = ChallengeError("reCAPTCHA image challenge presented (manual intervention required)")
                setattr(err, "failed_step", "recaptcha_challenge")
                raise err
        except ChallengeError:
            raise
        except Exception:
            pass
        await asyncio.sleep(0.4)
