"""Core architecture tests: unified registry, env settings, frequency gate, browser factory."""
from __future__ import annotations

import time
from types import SimpleNamespace

from app.browser.base import BrowserConfig
from app.browser.factory import make_provider
from app.carriers.registry import carrier_registry
from app.core.runner import Runner
from app.models import CarrierConfig
from app.settings import AppSettings, load_settings


def test_registry_resolves_canonical_codes_and_aliases():
    saia_cfg = CarrierConfig(id=1, carrierName="Saia", carrierCode="SAI001", billTo=134034, isActive=True)
    estes_cfg = CarrierConfig(id=2, carrierName="Estes", carrierCode="ESTE03", billTo=134034, isActive=True)
    fwda_cfg = CarrierConfig(id=3, carrierName="Forward Air", carrierCode="FORW-LTL", billTo=134034, isActive=True)

    saia = carrier_registry.create(saia_cfg)
    estes = carrier_registry.create(estes_cfg)
    fwda = carrier_registry.create(fwda_cfg)

    assert saia and saia.code == "SAIA"
    assert estes and estes.code == "ESTES"
    assert fwda and fwda.code == "FORWARDAIR"
    assert saia.tracking_url is None


def test_backend_runtime_values_overlay_runtime_fields_only():
    config = CarrierConfig(
        id=1,
        carrierName="Saia",
        carrierCode="SAI001",
        trackingUrl="https://backend.example/track",
        billTo=134034,
        customerName="Calix",
        processingFrequency=1439,
        processingDelay=3,
        isActive=True,
    )
    carrier = carrier_registry.create(config)
    assert carrier is not None
    assert carrier.tracking_url == "https://backend.example/track"
    assert carrier.effective_inter_pro_delay_s >= 3.0
    assert carrier.definition.input_selector == "#trackingNumbers"


def test_frequency_is_minutes_and_process_local():
    runner = Runner(SimpleNamespace(settings=AppSettings()), carrier_registry)
    config = CarrierConfig(
        id=1,
        carrierName="Saia",
        carrierCode="SAI001",
        trackingUrl="https://example.test",
        billTo=134034,
        customerName="Calix",
        processingFrequency=1439,
        isActive=True,
    )
    carrier = carrier_registry.create(config)
    assert carrier is not None
    assert runner._due(config, carrier, force=False) is True
    runner._last_run[(carrier.client_name, carrier.code, config.bill_to)] = time.time()
    assert runner._due(config, carrier, force=False) is False
    assert runner._due(config, carrier, force=True) is True
    config.processing_frequency = 0
    assert runner._due(config, carrier, force=False) is True


def test_settings_load_from_environment(monkeypatch):
    monkeypatch.setenv("TRACKER_BASE_URL", "https://backend.example")
    monkeypatch.setenv("RUN_INTERVAL_HOURS", "4")
    monkeypatch.setenv("MAX_CONCURRENT_CARRIERS", "2")
    settings = load_settings()
    assert settings.backend.base_url == "https://backend.example"
    assert settings.schedule.interval_hours == 4
    assert settings.max_concurrent_carriers == 2
    assert settings.browser_state_dir.startswith("app/runtime/")


def test_browser_factory_supports_playwright_and_patchright():
    pw_provider = make_provider(BrowserConfig(engine="playwright_stealth", headless=True), "app/runtime/browser")
    assert pw_provider.__class__.__name__ == "PlaywrightProvider"
    assert pw_provider.engine == "playwright"

    pr_provider = make_provider(BrowserConfig(engine="patchright", headless=True), "app/runtime/browser")
    assert pr_provider.__class__.__name__ == "PlaywrightProvider"
    assert pr_provider.engine == "patchright"
