"""Opt-in reCAPTCHA checkbox and headed human-assisted verification helper."""
from __future__ import annotations

import asyncio
import logging
import os

from app.browser.base import BrowserSession
from app.core.exceptions import ChallengeError

logger = logging.getLogger(__name__)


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

    logger.info("clicking reCAPTCHA checkbox for %s", carrier_code)
    try:
        if page is not None:
            await page.frame_locator(anchor_frame).locator(checkbox).click(timeout=5000)
        else:
            await session.click(checkbox, frame=anchor_frame)
    except Exception as exc:
        logger.warning("failed to click reCAPTCHA checkbox: %s", exc)
        return

    deadline = asyncio.get_running_loop().time() + 10.0
    while asyncio.get_running_loop().time() < deadline:
        try:
            if page is not None:
                if await page.frame_locator(anchor_frame).locator(checked_selector).is_visible():
                    logger.info("reCAPTCHA verified successfully for %s", carrier_code)
                    await asyncio.sleep(0.5)
                    return
            elif await session.is_visible(checked_selector, frame=anchor_frame):
                logger.info("reCAPTCHA verified successfully for %s", carrier_code)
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
                headless_override = os.environ.get("BROWSER_HEADLESS") or os.environ.get("HEADLESS")
                if headless_override is not None:
                    actual_headless = headless_override.lower() in ("1", "true", "yes")
                elif os.name == "posix" and not (
                    os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
                ):
                    actual_headless = True
                else:
                    actual_headless = headless_default

                is_headed = not actual_headless
                assist_mode = is_headed or os.environ.get("SCRAPER_ASSIST", "").lower() in (
                    "1",
                    "true",
                    "yes",
                )
                if assist_mode:
                    logger.info(
                        "reCAPTCHA challenge presented for %s; waiting up to %.1fs for human-assisted verification in browser...",
                        carrier_code,
                        assist_wait_s,
                    )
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
                            logger.info(
                                "reCAPTCHA challenge resolved via human assistance for %s; saving session state and resuming",
                                carrier_code,
                            )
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
        except Exception as loop_exc:
            logger.debug("reCAPTCHA poll exception: %s", loop_exc)
        await asyncio.sleep(0.4)
