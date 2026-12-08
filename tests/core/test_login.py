"""Tests for the shared carrier portal login layer."""
from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.browser.base import CapturedResponse
from app.carriers.base import BaseCarrier, CarrierDefinition
from app.carriers.shared.login import (
    LoginConfig,
    LoginCredentialsMissingError,
    LoginFailedError,
    MFAChallengeError,
    ensure_logged_in,
)
from app.core.exceptions import ChallengeError
from app.models import CarrierConfig, ScrapeBatchResult, TrackingJob, TrackingResult
from tests.carriers.conftest import MockProvider, MockSession, make_carrier_config, make_jobs


class LoginTestSession(MockSession):
    def __init__(self, *, discovered_forms=None, **kwargs):
        super().__init__(**kwargs)
        self._discovered_forms = list(discovered_forms or [])
        self.hidden_on_submit = set()
        self.revealed_on_submit = set()
        self.blocked = False

    async def discover_login_form(self):
        if self._discovered_forms:
            if len(self._discovered_forms) > 1:
                return self._discovered_forms.pop(0)
            return self._discovered_forms[0]
        return None

    async def click(self, selector: str, frame: str | None = None, force: bool = False) -> None:
        await super().click(selector, frame=frame, force=force)
        if selector in self.hidden_on_submit:
            self.visible_selectors.discard(selector)
        if selector == "#login-submit" or selector == "#open-login":
            for sel in self.hidden_on_submit:
                self.visible_selectors.discard(sel)
            for sel in self.revealed_on_submit:
                self.visible_selectors.add(sel)

    async def looks_blocked(self, markers: list[str] | None = None) -> bool:
        return self.blocked


@pytest.mark.asyncio
async def test_ensure_logged_in_skips_when_no_credentials():
    session = LoginTestSession()
    ran = await ensure_logged_in(
        session,
        carrier_code="TEST",
        user_name=None,
        password=None,
    )
    assert ran is False
    assert session.clicks == 0


@pytest.mark.asyncio
async def test_ensure_logged_in_raises_when_required_and_missing():
    session = LoginTestSession()
    with pytest.raises(LoginCredentialsMissingError):
        await ensure_logged_in(
            session,
            carrier_code="TEST",
            user_name="",
            password=None,
            login_config=LoginConfig(required=True),
        )


@pytest.mark.asyncio
async def test_ensure_logged_in_auto_discovers_modal_and_submits():
    session = LoginTestSession(
        visible_selectors={"#open-login", "#email", "#password", "#login-submit"},
        discovered_forms=[
            {"username": None, "password": None, "submit": None, "open": "#open-login"},
            {"username": "#email", "password": "#password", "submit": "#login-submit", "open": None},
        ],
    )
    session.hidden_on_submit = {"#password"}

    ran = await ensure_logged_in(
        session,
        carrier_code="TEST",
        user_name="ops@calix.com",
        password=SecretStr("DecryptedPass!"),
    )

    assert ran is True
    assert session.filled_values["#email"] == "ops@calix.com"
    assert session.filled_values["#password"] == "DecryptedPass!"
    assert ("#open-login", False) in session.clicked_selectors
    assert ("#login-submit", False) in session.clicked_selectors
    assert session.state_saved is True


@pytest.mark.asyncio
async def test_ensure_logged_in_two_step_email_then_password():
    session = LoginTestSession(
        visible_selectors={"#email", "#next-btn"},
        discovered_forms=[
            {"username": "#email", "password": None, "submit": "#next-btn", "open": None},
            {"username": None, "password": "#password", "submit": "#login-submit", "open": None},
        ],
    )
    session.hidden_on_submit = {"#password"}

    async def click_with_step(selector: str, frame: str | None = None, force: bool = False) -> None:
        await MockSession.click(session, selector, frame=frame, force=force)
        if selector == "#next-btn":
            session.visible_selectors.add("#password")
        elif selector == "#login-submit":
            session.visible_selectors.discard("#password")

    session.click = click_with_step

    ran = await ensure_logged_in(
        session,
        carrier_code="TEST",
        user_name="ops@calix.com",
        password=SecretStr("TwoStepPass!"),
    )
    assert ran is True
    assert session.filled_values["#email"] == "ops@calix.com"
    assert session.filled_values["#password"] == "TwoStepPass!"
    assert session.state_saved is True


@pytest.mark.asyncio
async def test_ensure_logged_in_detects_invalid_credentials_and_mfa():
    bad_session = LoginTestSession(
        visible_selectors={"#email", "#password", "#login-submit"},
        discovered_forms=[{"username": "#email", "password": "#password", "submit": "#login-submit", "open": None}],
        eval_results={"invalid credentials": True},
    )
    with pytest.raises(LoginFailedError):
        await ensure_logged_in(
            bad_session,
            carrier_code="TEST",
            user_name="ops@calix.com",
            password=SecretStr("wrong"),
        )

    mfa_session = LoginTestSession(
        visible_selectors={"#email", "#password", "#login-submit"},
        discovered_forms=[{"username": "#email", "password": "#password", "submit": "#login-submit", "open": None}],
        eval_results={"verification code": True},
    )
    with pytest.raises(MFAChallengeError):
        await ensure_logged_in(
            mfa_session,
            carrier_code="TEST",
            user_name="ops@calix.com",
            password=SecretStr("pass"),
        )

    blocked_session = LoginTestSession(
        visible_selectors={"#email", "#password", "#login-submit"},
        discovered_forms=[{"username": "#email", "password": "#password", "submit": "#login-submit", "open": None}],
    )
    blocked_session.blocked = True
    with pytest.raises(ChallengeError):
        await ensure_logged_in(
            blocked_session,
            carrier_code="TEST",
            user_name="ops@calix.com",
            password=SecretStr("pass"),
        )


@pytest.mark.asyncio
async def test_base_carrier_runs_shared_login_before_scrape_chunk(tmp_path):
    class DummyCarrier(BaseCarrier):
        definition = CarrierDefinition(
            code="DUMMY",
            name="Dummy Carrier",
            landing_settle_s=0.0,
            action_min_delay_s=0.0,
            action_max_delay_s=0.0,
        )

        async def scrape_chunk(self, session, chunk, result: ScrapeBatchResult) -> None:
            for job in chunk:
                self.record_pro_response(job.search_value, {"ok": True}, result)

        def parse_response(self, raw, job: TrackingJob) -> TrackingResult:
            return TrackingResult(reference=job.search_value, carrier_code=self.code, bill_to=str(job.carrier.bill_to))

    session = LoginTestSession(
        visible_selectors={"#email", "#password", "#login-submit"},
        discovered_forms=[{"username": "#email", "password": "#password", "submit": "#login-submit", "open": None}],
    )
    session.hidden_on_submit = {"#password"}

    cfg = make_carrier_config(carrier_code="DUMMY").model_copy(
        update={"user_name": "portal@calix.com", "password": SecretStr("MyPortalSecret")}
    )
    jobs = make_jobs(["PRO1"], carrier_code="DUMMY")
    jobs = [job.model_copy(update={"carrier": cfg}) for job in jobs]

    carrier = DummyCarrier(runtime_config=cfg, debug_dir=str(tmp_path))
    batch_res = await carrier.track_batch(MockProvider(session), jobs)

    assert session.filled_values["#email"] == "portal@calix.com"
    assert session.filled_values["#password"] == "MyPortalSecret"
    assert batch_res.outcomes["PRO1"] == "found"


@pytest.mark.asyncio
async def test_ensure_logged_in_skips_when_already_authenticated_via_storage_state():
    session = LoginTestSession(
        visible_selectors={'input[placeholder*="Search" i]'},
    )
    ran = await ensure_logged_in(
        session,
        carrier_code="NGT",
        user_name="portal@calix.com",
        password=SecretStr("MyPortalSecret"),
        login_config=LoginConfig(
            username_selector="#email",
            password_selector="#password",
            submit_selector='button[type="submit"]',
            success_selector='input[placeholder*="Search" i]',
        ),
        input_selector='input[placeholder*="Search" i]',
    )
    assert ran is False
    assert session.clicks == 0
