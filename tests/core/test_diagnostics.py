"""Unit tests for diagnostics, traced_step, outcome classification, and crash hooks."""
from __future__ import annotations

import asyncio
import io
import logging
import sys
from types import SimpleNamespace

import pytest

from app.browser.base import BrowserProvider, BrowserSession, CapturedResponse
from app.carriers.registry import carrier_registry
from app.carriers.saia import SAIA_CONFIG, SaiaCarrier
from app.core import diagnostics
from app.core.diagnostics import (
    check_block_page,
    format_environment_report_text,
    get_environment_report,
    install_exception_hooks,
    log_environment_report,
    mask_proxy_url,
    setup_asyncio_exception_handler,
    traced_step,
)
from app.core.runner import Runner
from app.logging_setup import ConsoleFormatter
from app.models import CarrierConfig
from app.settings import AppSettings
from tests.carriers.conftest import MockProvider, MockSession, make_jobs


def test_traced_step_sync_and_failure(caplog):
    test_logger = logging.getLogger("test_traced_step_sync")
    with caplog.at_level("INFO", logger="test_traced_step_sync"):
        with traced_step(2, "launch browser", log_obj=test_logger) as step:
            step.set_info(channel="chrome")
    assert "[STEP 2/13] launch browser START" in caplog.text
    assert "[STEP 2/13] launch browser OK elapsed_ms=" in caplog.text
    assert "channel=chrome" in caplog.text

    fail_logger = logging.getLogger("test_traced_step_fail")
    with caplog.at_level("INFO", logger="test_traced_step_fail"):
        with pytest.raises(NotImplementedError) as exc_info:
            with traced_step(1, "start playwright driver", log_obj=fail_logger):
                raise NotImplementedError("SelectorEventLoop cannot spawn subprocess on Windows")
    assert getattr(exc_info.value, "failed_step") == "start playwright driver"
    assert getattr(exc_info.value, "failed_step_num") == 1


@pytest.mark.asyncio
async def test_traced_step_async_success_and_failure(caplog):
    test_logger = logging.getLogger("test_traced_step_async")
    with caplog.at_level("INFO", logger="test_traced_step_async"):
        async with traced_step(7, "navigate to tracking URL", log_obj=test_logger) as step:
            await asyncio.sleep(0.01)
            step.set_info(http_status=200)
    assert "[STEP 7/13] navigate to tracking URL OK elapsed_ms=" in caplog.text

    with pytest.raises(RuntimeError) as exc_info:
        async with traced_step("launch browser", log_obj=test_logger):
            raise RuntimeError("Executable not found")
    assert getattr(exc_info.value, "failed_step") == "launch browser"
    assert getattr(exc_info.value, "failed_step_num") == 2


@pytest.mark.asyncio
async def test_outcome_classified_as_error_on_launch_failure(tmp_path):
    class LaunchFailingProvider(BrowserProvider):
        async def open_session(self, key: str) -> BrowserSession:
            exc = RuntimeError("Executable not found")
            exc.failed_step = "launch browser"
            raise exc

        async def close(self):
            pass

    carrier = SaiaCarrier(debug_dir=str(tmp_path))
    jobs = make_jobs(["PRO1", "PRO2"], carrier_code="SAI001")
    result = await carrier.track_batch(LaunchFailingProvider(), jobs)

    assert result.outcomes["PRO1"] == "error"
    assert result.outcomes["PRO2"] == "error"
    assert result.failed_step == "launch browser"
    assert result.error_type == "RuntimeError"
    assert result.first_error == "RuntimeError@launch browser"


@pytest.mark.asyncio
async def test_outcome_classified_as_missing_when_no_response_for_pro(tmp_path):
    from app.carriers.estes import ESTES_CONFIG, EstesCarrier

    url = "https://myestes-api.estes-express.com/shipmenttracking/history"
    responses = {
        "1111111111\n2222222222": [
            CapturedResponse(url, 200, {"data": [{"pro": "1111111111", "status": {"conciseStatus": "In Transit"}}]})
        ],
    }
    session = MockSession(responses)
    carrier = EstesCarrier(debug_dir=str(tmp_path))
    carrier.definition = ESTES_CONFIG.model_copy(
        update={
            "batch_size": 2,
            "landing_settle_s": 0.0,
            "pre_submit_delay_s": 0.0,
            "action_min_delay_s": 0.0,
            "action_max_delay_s": 0.0,
            "idle_window_s": 0.01,
            "retry_missing_individually": False,
        }
    )
    jobs = make_jobs(["1111111111", "2222222222"], carrier_code="ESTE03")
    result = await carrier.track_batch(MockProvider(session), jobs)

    assert result.outcomes["1111111111"] == "found"
    assert result.outcomes["2222222222"] == "missing"
    assert result.missing == ["2222222222"]
    assert result.errors == []


def test_environment_report_masks_proxies_and_lists_carriers(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://myuser:mypassword@corporate-proxy.com:3128")
    monkeypatch.setenv("HTTPS_PROXY", "https://admin:supersecret@secure-proxy.com:8443")
    monkeypatch.setattr(diagnostics, "get_chromium_executable_path", lambda: ("/mock/chromium", True))

    assert mask_proxy_url("http://user:secret123@proxy.example.com:8080") == "http://user:***@proxy.example.com:8080"
    assert mask_proxy_url(None) == ""

    report = get_environment_report(registry=carrier_registry)
    assert report["proxies"]["HTTP_PROXY"] == "http://myuser:***@corporate-proxy.com:3128"
    assert "mypassword" not in str(report)
    assert "supersecret" not in str(report)
    assert "scrapling" not in report["packages"]
    assert {"ESTES", "SAIA", "FORWARDAIR"}.issubset(report["carriers"].keys())


def test_exception_hooks_and_block_page_detection(caplog):
    test_logger = logging.getLogger("test_hooks")
    install_exception_hooks(test_logger)
    with caplog.at_level("CRITICAL", logger="test_hooks"):
        try:
            raise ValueError("Test uncaught sys exception")
        except ValueError:
            sys.excepthook(*sys.exc_info())
    assert "Uncaught sys exception: ValueError: Test uncaught sys exception" in caplog.text

    async_logger = logging.getLogger("test_async_hook")
    loop = asyncio.new_event_loop()
    try:
        setup_asyncio_exception_handler(loop, async_logger)
        with caplog.at_level("ERROR", logger="test_async_hook"):
            loop.call_exception_handler({"message": "Task crashed", "exception": RuntimeError("boom")})
        assert "Asyncio unhandled exception: Task crashed (exc=boom)" in caplog.text
    finally:
        loop.close()

    assert check_block_page("Please verify you are human", "https://carrier.com", 200, "Verify") == "marker: verify you are human"
    assert check_block_page("Access Denied", "https://carrier.com", 403, "Access Denied") == "HTTP 403"
    assert check_block_page("Normal tracking page", "https://carrier.com", 200, "Track") is None


def test_log_environment_report_does_not_append_raw_dict(monkeypatch, tmp_path):
    monkeypatch.setattr(diagnostics, "get_chromium_executable_path", lambda: ("/mock/chromium", True))

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(ConsoleFormatter())
    test_logger = logging.getLogger("test_env_report_console_clean")
    test_logger.handlers[:] = [handler]
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False

    settings = AppSettings(logs_dir=str(tmp_path / "logs"))
    try:
        report = log_environment_report(settings=settings, registry=carrier_registry, log_obj=test_logger)
    finally:
        test_logger.handlers.clear()

    output = stream.getvalue()
    assert "--- ENVIRONMENT REPORT ---" in output
    assert "--- END ENVIRONMENT REPORT ---" in output
    assert "env_report={" not in output
    assert "env_report=" not in output
    assert output.rstrip().endswith("--- END ENVIRONMENT REPORT ---")
    assert format_environment_report_text(report) in output


@pytest.mark.asyncio
async def test_runner_run_once_info_skips_env_report_and_counts_empty_intake(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("SCRAPER_DEBUG", raising=False)
    monkeypatch.setattr(diagnostics, "get_chromium_executable_path", lambda: ("/mock/chromium", True))

    config = CarrierConfig(
        id=1,
        carrierName="Saia",
        carrierCode="SAI001",
        trackingUrl="https://www.saia.com/track",
        billTo=134034,
        customerName="Calix",
        processingFrequency=0,
        isActive=True,
    )

    class EmptyBackend:
        async def get_carrier_configs(self):
            return [config]

        async def get_shipments(self, bill_to, carrier_code):
            return []

    settings = AppSettings(
        logs_dir=str(tmp_path / "logs"),
        debug_dir=str(tmp_path / "debug"),
        browser_state_dir=str(tmp_path / "browser"),
    )
    services = SimpleNamespace(settings=settings, backend=EmptyBackend(), queue=None, provider_factory=None)
    runner = Runner(services, carrier_registry)

    with caplog.at_level(logging.INFO):
        result = await runner.run_once(force=True)

    assert result["scrape_results"] == []
    assert "--- ENVIRONMENT REPORT ---" not in caplog.text
    assert "--- END ENVIRONMENT REPORT ---" not in caplog.text
    assert "env_report={" not in caplog.text
    assert "no pending shipments to scrape" in caplog.text

    complete_records = [r for r in caplog.records if r.getMessage() == "run complete"]
    assert len(complete_records) == 1
    fields = getattr(complete_records[0], "fields", {})
    assert fields["carriers_fetched"] == 1
    assert fields["carriers_processed"] == 0
    assert fields["jobs_built"] == 0

    log_text = runner.last_log_file.read_text(encoding="utf-8")
    assert "--- ENVIRONMENT REPORT ---" not in log_text
    assert "--- END ENVIRONMENT REPORT ---" not in log_text
    assert "env_report={" not in log_text
    assert "carriers_fetched=1" in log_text


@pytest.mark.asyncio
async def test_runner_run_once_emits_clean_env_report_when_debug_enabled(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(diagnostics, "get_chromium_executable_path", lambda: ("/mock/chromium", True))

    class EmptyBackend:
        async def get_carrier_configs(self):
            return []

        async def get_shipments(self, bill_to, carrier_code):
            return []

    settings = AppSettings(
        logs_dir=str(tmp_path / "logs"),
        debug_dir=str(tmp_path / "debug"),
        browser_state_dir=str(tmp_path / "browser"),
    )
    services = SimpleNamespace(settings=settings, backend=EmptyBackend(), queue=None, provider_factory=None)
    runner = Runner(services, carrier_registry)

    # Case 1: SCRAPER_DEBUG=1 at INFO level
    monkeypatch.setenv("SCRAPER_DEBUG", "1")
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await runner.run_once(force=True)
    assert "--- ENVIRONMENT REPORT ---" in caplog.text
    assert "--- END ENVIRONMENT REPORT ---" in caplog.text
    file_text = runner.last_log_file.read_text(encoding="utf-8")
    assert "--- ENVIRONMENT REPORT ---" in file_text
    assert "env_report={" not in file_text

    # Case 2: Logger at DEBUG level without SCRAPER_DEBUG
    monkeypatch.delenv("SCRAPER_DEBUG", raising=False)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        await runner.run_once(force=True)
    assert "--- ENVIRONMENT REPORT ---" in caplog.text
    assert "--- END ENVIRONMENT REPORT ---" in caplog.text
    file_text = runner.last_log_file.read_text(encoding="utf-8")
    assert "--- ENVIRONMENT REPORT ---" in file_text
    assert "env_report={" not in file_text
