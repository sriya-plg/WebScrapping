# Codebase Modularization Plan

This document provides a concrete, code-level modularization plan for `c:\projects\WebScrapping` based on direct inspection of every source, configuration, script, and test file in the repository. No source files were modified during this analysis.

---

## 1. Executive Summary & Key Findings

The codebase is organized around three clean architectural pillars (`app/backend/`, `app/carriers/`, `app/tms/`), supported by `app/browser/` and `app/core/`. While the high-level separation is sound, code-level inspection revealed several structural issues:

1. **Duplicate Browser Automation Framework (`patchright`)**: Both `playwright` (with `playwright-stealth`) and `patchright` (an undetected Playwright fork) are installed and wired through `BrowserConfig.engine`, `app/browser/factory.py`, `app/browser/playwright_provider.py`, `app/core/diagnostics.py`, and three of the four carrier configs (`fedex`, `forward_air`, `saia`).
2. **Circular & Bidirectional Dependencies**:
   - `app/logging_setup.py` ↔ `app/core/diagnostics.py` (mutual runtime imports).
   - `app/core/runner.py` → `app/carriers/base.py` → `app/core/diagnostics.py` & `app/core/exceptions.py` (bidirectional `core` ↔ `carriers` coupling).
   - `app/browser/playwright_provider.py` → `app/core/diagnostics.py` (`browser` depends upward on `core`).
3. **Oversized Multi-Responsibility Modules**:
   - `app/core/diagnostics.py` (553 lines) mixes four unrelated concerns: environment reporting, step lifecycle tracing (`traced_step`), failure artifact/block-page helpers, and global crash/stderr hooks.
   - `app/browser/playwright_provider.py` (559 lines) mixes browser/driver lifecycle (`PlaywrightProvider`), session DOM interaction (`_PWSession`), JS search-box discovery (`_DISCOVER_JS`), and network JSON capture (`capture_all`).
   - `app/carriers/base.py` (523 lines) mixes declarative config models, batch execution/retry orchestration, block detection, and dual diagnostic artifact saving.
4. **Duplicated Logic Across Modules**:
   - Carrier/client config resolution is duplicated across `app/main.py`, `app/tools/diagnose.py`, and `scripts/probe.py`.
   - Headless/display environment resolution (`BROWSER_HEADLESS`, `HEADLESS`, `DISPLAY`, `WAYLAND_DISPLAY`) is duplicated in 4 places (`app/core/runner.py`, `app/browser/playwright_provider.py`, `app/core/diagnostics.py`, `app/carriers/shared/recaptcha.py`).
   - Block-page marker lists are duplicated in `app/browser/base.py` (`DEFAULT_BLOCK_MARKERS`) and `app/core/diagnostics.py` (`BLOCK_PAGE_MARKERS`).
   - Steps 8–12 scraping boilerplate (`resolve_tracking_controls`, `wait_before_submit`, `capture_all`, `looks_blocked`, `check_not_found_markers`, `TimeoutError` logging) is repeated across all four carrier `scraper.py` modules.
   - Mapper helpers (`_compose_city_state`, event-level status fallback loop, date+time composition) are repeated across `mapper.py` files.
5. **Dead Code, Latent Bugs & Stale Artifacts**:
   - `CarrierLimits` (`app/carriers/base.py`) is defined and populated in all four carrier configs but never read at runtime.
   - `app/carriers/fedex/scraper.py` calls `await session.wait_for_timeout(1.5)` (line 194), which does not exist on `BrowserSession` or `_PWSession` (latent `AttributeError`).
   - `app/runtime/tools/validate_estes_payload.py` imports deleted legacy modules (`app.carriers.estes.profile`, `app.settings.CarrierSpec`, `app.core.mapper`, `app.core.carrier_activity`, `app.core.scraper`, `CarrierAccount`).

---

## 2. Playwright-Only Standardization

**Requirement:** Playwright must remain the only browser automation framework. Eliminate `patchright` and duplicate engine branching without introducing any other automation tool.

### Current `patchright` Footprint
| File | Current Usage | Action Required |
|---|---|---|
| `pyproject.toml`, `requirements.txt` | Declares `patchright>=1.50` alongside `playwright>=1.45` and `playwright-stealth>=1.0.6`. | Remove `patchright>=1.50` from both files and regenerate `uv.lock`. |
| `app/browser/base.py` | `BrowserConfig.engine: Literal["playwright_stealth", "patchright"] = "playwright_stealth"` | Replace `engine` with `stealth: bool = True` (or `engine: Literal["playwright"] = "playwright"` + `stealth: bool = True`). Keeping `stealth: bool = True` preserves per-carrier toggleability while keeping Playwright as the sole engine. |
| `app/browser/factory.py` | Branches on `cfg.engine == "playwright_stealth"` vs `"patchright"`, passing `engine=` and `stealth=` to `PlaywrightProvider`. | Simplify `make_provider(cfg, state_dir)` to instantiate `PlaywrightProvider(cfg, state_dir)` directly. |
| `app/browser/playwright_provider.py` | Conditionally imports `patchright.async_api` vs `playwright.async_api` (lines 449–453); gates `--disable-blink-features=AutomationControlled` and `_apply_stealth()` on `self.engine == "playwright"`. | Import only `playwright.async_api.async_playwright`. Apply `_apply_stealth(context)` and Chromium anti-detection args based on `self.cfg.stealth`. |
| `app/carriers/fedex/config.py`, `app/carriers/forward_air/config.py`, `app/carriers/saia/config.py` | All three configure `BrowserConfig(engine="patchright", headless=False, channel="chrome")`. | Switch to `BrowserConfig(stealth=True, headless=False, channel="chrome")` (Playwright with Chrome channel and stealth). |
| `app/core/diagnostics.py` | `get_environment_report()` and `format_environment_report_text()` inspect `get_package_version("patchright")`. | Remove `patchright` from the environment report package dictionary and text output. |
| `tests/carriers/test_carrier_contracts.py`, `tests/core/test_core.py` | Asserts `defn.browser.engine in ("playwright_stealth", "patchright")` and tests `make_provider` with `engine="patchright"`. | Update contract assertion to verify Playwright-only `BrowserConfig` and `stealth` flag. |

---

## 3. Registry Organization Analysis

**Constraint:** Registries are already implemented. Do not recreate them; analyze and reorganize them cleanly.

### Existing Registries
1. **`CarrierRegistry` (`app/carriers/registry.py`)**:
   - **Structure:** Holds `BUILTIN_CARRIERS: tuple[type[BaseCarrier], ...]` (`EstesCarrier`, `FedExCarrier`, `ForwardAirCarrier`, `SaiaCarrier`) and maps normalized uppercase `code` and `aliases` in `_by_key: dict[str, type[BaseCarrier]]`, rejecting duplicate keys at construction time.
   - **Instantiation:** `carrier_registry = CarrierRegistry()` is created at module import time.
   - **Consumers:** `app/main.py`, `app/core/runner.py`, `app/tools/diagnose.py`, `scripts/probe.py`, `tests/carriers/test_carrier_contracts.py`, `tests/core/test_core.py`, `tests/core/test_diagnostics.py`, `tests/carriers/fedex/test_fedex.py`.
   - **Issues Identified:**
     - **Eager transitive import coupling:** `app/carriers/__init__.py` exports `carrier_registry`, which imports `app/carriers/registry.py`, which eagerly imports all four carrier packages (`estes`, `fedex`, `forward_air`, `saia`), each importing `base.py`, `shared/*`, `core/diagnostics.py`, and `tms/payload.py`. Any lightweight script or test importing `app.carriers` pulls in the entire scraping stack.
     - **Duplicated lookup/matching logic outside the registry:** `app/main.py` (`assist`), `app/tools/diagnose.py` (`run_diagnose`), and `scripts/probe.py` (`find_carrier_config`) each reimplement identifier matching (`code`, `carrier_code`, `aliases`) and client matching (`client_name`, `bill_to`, `customer_name`) against a list of `CarrierConfig`s instead of calling a single helper on `CarrierRegistry` (e.g., `registry.match_config(configs, carrier_code, client=...)`).
   - **Recommended Reorganization (No Rewrite):**
     - Keep `CarrierRegistry` and `carrier_registry` in `app/carriers/registry.py` with their exact public API (`register`, `resolve_class`, `create`, `all_classes`, `codes`).
     - Add a `match_config(configs, carrier_code, client=None, debug_dir=...)` method (or pure resolver helper) on `CarrierRegistry` so `app/main.py`, `app/tools/diagnose.py`, and `scripts/probe.py` share one canonical resolution path.
     - Keep `app/carriers/__init__.py` minimal (or lazy) so importing `app.carriers.base` or `app.carriers.shared` does not force-load `BUILTIN_CARRIERS`.

2. **Secret Redaction Registry (`app/logging_setup.py`)**:
   - **Structure:** Module-level `_SECRETS: set[str]` populated by `register_secret(value)` and consumed by `redact(text)`.
   - **Consumers:** `app/backend/client.py` (registers `config.password`), `app/core/runner.py` (registers `job.carrier.password`), `app/core/diagnostics.py` (imports `redact`).
   - **Recommended Reorganization:** Extract `redact()` and `register_secret()` into a tiny zero-dependency utility (e.g., `app/core/redaction.py` or keep in `app/logging_setup.py` while removing `logging_setup.py`'s reverse import of `app.core.diagnostics`).

---

## 4. Dependency Analysis

### 4.1 Circular & Upward Dependencies

```text
CURRENT (problematic edges marked with [!]):
  app/logging_setup.py  <──[!]──>  app/core/diagnostics.py
  app/core/runner.py    ────────>  app/carriers/base.py  ──[!]──>  app/core/diagnostics.py
                                                        ──[!]──>  app/core/exceptions.py
  app/browser/playwright_provider.py  ──[!]──>  app/core/diagnostics.py
  app/carriers/shared/recaptcha.py    ──[!]──>  app/core/exceptions.py
```

- **`app/logging_setup.py` ↔ `app/core/diagnostics.py`**: `logging_setup.py` imports `install_exception_hooks` and `StderrTee` inside `setup_logging()` / `run_file_logger()` (wrapped in `try/except`), while `diagnostics.py` imports `redact` from `logging_setup.py` at top level.
- **`app/browser/playwright_provider.py` → `app/core/diagnostics.py`**: The low-level browser driver imports `traced_step` from `app/core/diagnostics.py`. Browser layer should not depend on `app/core/`.
- **`app/carriers/*` ↔ `app/core/*`**: `runner.py` (in `core`) orchestrates `BaseCarrier` (in `carriers`), while `BaseCarrier` and all four carrier scrapers import `traced_step`, `save_failure_artifacts`, `check_block_page`, and `ChallengeError` from `app/core/`.

**Resolution:** Move cross-cutting primitives (`traced_step`, `ChallengeError`, `ScrapeConfigError`, `check_block_page` / `BLOCK_PAGE_MARKERS`, `effective_headless`) into a dependency-free shared layer (or `app/observability/` + `app/core/exceptions.py` without upward imports) so dependency flow is strictly acyclic:
`app/main.py` → `app/core/` → `app/carriers/` → `app/browser/` → `app/observability/` (and `app/models.py`, `app/tms/`, `app/backend/`).

### 4.2 Duplicate Code Inventory

| Duplication | Locations | Consolidation Target |
|---|---|---|
| **Headless env resolution** (`BROWSER_HEADLESS`, `HEADLESS`, `DISPLAY`, `WAYLAND_DISPLAY`) | `app/core/runner.py:28-34`, `app/browser/playwright_provider.py:456-461`, `app/core/diagnostics.py:156-161`, `app/carriers/shared/recaptcha.py:89-97` | Single `resolve_headless(configured: bool) -> bool` helper in `app/browser/config.py` (or `session_utils.py`). |
| **Block page markers** | `app/browser/base.py:11-19` (`DEFAULT_BLOCK_MARKERS`) vs `app/core/diagnostics.py:30-42` (`BLOCK_PAGE_MARKERS`) | Single `DEFAULT_BLOCK_MARKERS` constant in `app/browser/` (imported by `diagnostics` if needed). |
| **Carrier + client matching** | `app/main.py:39-50`, `app/tools/diagnose.py:89-107`, `scripts/probe.py:35-57` | `CarrierRegistry.match_config(...)` in `app/carriers/registry.py`. |
| **Not-found DOM markers** | `app/carriers/forward_air/scraper.py:28-32`, `app/carriers/saia/scraper.py:34-38` | `DEFAULT_NOT_FOUND_MARKERS` on `CarrierDefinition` in `app/carriers/base.py`. |
| **Steps 8–12 scrape boilerplate** | `estes/scraper.py`, `fedex/scraper.py`, `forward_air/scraper.py`, `saia/scraper.py` | Shared step helpers in `app/carriers/shared/browser_actions.py` (e.g., `capture_matching_responses(...)` handling `capture_all`, `looks_blocked`, `check_not_found_markers`, and `TimeoutError` logging). |
| **Mapper helpers** (`_compose_city_state`, event status fallback loop, date+time composition) | `fedex/mapper.py` & `saia/mapper.py`; status fallback in all 4 `mapper.py` files | Extract `compose_city_state`, `compose_date_time`, and `infer_status_from_events` into `app/carriers/shared/parsing.py`. |
| **Dual failure artifact writers** | `save_failure_artifacts` (`app/core/diagnostics.py`) and `save_diagnostic` (`app/carriers/shared/browser_actions.py`) both invoked in `BaseCarrier._record_failure` | Consolidate into one failure-artifact writer under `app/observability/artifacts.py` (or `diagnostics`), eliminating duplicate screenshots per failure. |

### 4.3 Unnecessary Abstractions, Dead Code & Bugs

1. **`CarrierLimits` (`app/carriers/base.py:45-56`)**: Defined on `CarrierDefinition` and configured on all 4 carriers, but never read by `Runner`, `BaseCarrier`, or any scraper. Either remove it or wire retry/concurrency if intended; if unused, removing it eliminates dead schema.
2. **Unused `BaseCarrier.build_activity_payload` vs per-carrier wrappers**: Each carrier `mapper.py` defines `build_<carrier>_activity` which simply forwards to `app.tms.payload.build_activity_payload` with 2–3 boolean flags, and each `scraper.py` overrides `build_activity_payload` to call that wrapper. Keeping a declarative `activity_options` dict/dataclass on `CarrierDefinition` (or keeping the thin function if preferred) removes 4 identical override methods.
3. **Latent Bug in `app/carriers/fedex/scraper.py:194`**: Calls `await session.wait_for_timeout(1.5)`, which does not exist on `BrowserSession` or `_PWSession` (should be `await asyncio.sleep(1.5)`).
4. **Interface Drift on `BrowserSession` (`app/browser/base.py`)**: `_PWSession` implements `set_input_value()` and `wait_ready()`, which are called via `getattr(session, ...)` in `app/carriers/shared/browser_actions.py` instead of being declared as optional/default methods on `BrowserSession` ABC.
5. **Stale Legacy Script (`app/runtime/tools/validate_estes_payload.py`)**: Imports non-existent pre-refactor modules (`app.carriers.estes.profile`, `app.core.mapper`, etc.). Should be updated to use `EstesCarrier` / `parse_estes_response` / `build_estes_activity` or removed.

---

## 5. Code-Level Modularization Recommendations

### 5.1 Split `app/core/diagnostics.py` (553 lines → 3 focused modules)
- **`app/observability/tracing.py`**: `CANONICAL_STEPS`, `traced_step`. Zero dependencies on `browser`, `carriers`, or `backend`.
- **`app/observability/crash_hooks.py`**: `install_exception_hooks`, `setup_asyncio_exception_handler`, `StderrTee`.
- **`app/observability/env_report.py`**: `get_environment_report`, `format_environment_report_text`, `log_environment_report`, `get_chromium_executable_path`, `get_package_version`, `check_directory_writable`, `get_free_disk_space_gb`, `mask_proxy_url`.
- **`app/observability/artifacts.py`**: `save_failure_artifacts`, `check_block_page` (importing `DEFAULT_BLOCK_MARKERS` from `app/browser/base.py`, merging `save_diagnostic` from `browser_actions.py`).
*(Note: Keep re-exports in `app/core/diagnostics.py` during transition if needed by existing callers/tests, then remove once callers are updated.)*

### 5.2 Split `app/browser/playwright_provider.py` (559 lines → 3 focused modules)
- **`app/browser/playwright_provider.py`**: `PlaywrightProvider` (driver startup, browser launch, CDP port, context creation, `_apply_stealth`, `_attach_page_listeners`, `close`).
- **`app/browser/playwright_session.py`**: `_PWSession` (DOM interactions, `set_input_value`, `wait_ready`, `capture_all`, `looks_blocked`, `save_state`, `close`).
- **`app/browser/discovery.py`**: `_DISCOVER_JS` search-box heuristic (and `DEFAULT_CONSENT_SELECTORS` / `resolve_headless` in `session_utils.py`).

### 5.3 Slim `app/carriers/base.py` (523 lines)
- Move `BaseCarrier._record_failure` artifact/error formatting and `track_batch` chunk/retry orchestration cleanly; keep `CarrierDefinition` and `BaseCarrier` focused on the carrier contract (`scrape_chunk`, `parse_response`, `build_activity_payload`, `classify_raw`).
- Remove unused `CarrierLimits` (or document/wire it if a circuit breaker is actually desired).

### 5.4 Extract Common Carrier Scraping & Mapping Helpers
- In **`app/carriers/shared/browser_actions.py`**: Add `capture_matching_responses(session, action, pattern, *, timeout_s, idle_window_s, block_markers, not_found_markers, pros, until=None)` to eliminate the 30-line duplicated Step 11 block across `estes`, `fedex`, `forward_air`, and `saia`.
- In **`app/carriers/shared/parsing.py`**: Add `compose_city_state()`, `compose_date_time()`, and `infer_status_from_events()` to remove duplication across all four `mapper.py` files.

### 5.5 Clean Up `app/logging_setup.py`
- Remove the `try/except` reverse import of `app.core.diagnostics` (`install_exception_hooks`, `StderrTee`). Instead, let `app/main.py` (and `app/tools/diagnose.py`) explicitly call `install_exception_hooks()` during startup, or import `StderrTee` from `app/observability/crash_hooks.py` (which has no dependency on `logging_setup.py`).

---

## 6. Proposed Folder Structure & File Mapping

This structure preserves the existing three-pillar layout without introducing unnecessary wrappers or deep nesting:

```text
app/
├── main.py                     # CLI entry point (run-once, daemon, assist)
├── settings.py                 # Env-driven AppSettings, BackendSettings, ScheduleSettings, AlertSettings
├── models.py                   # Core domain models (CarrierConfig, ShipmentRef, TrackingJob, TrackingResult, ScrapeBatchResult)
├── logging_setup.py            # Structured JSON/Console formatters, secret redaction, run_file_logger
├── backend/
│   └── client.py               # PLG HTTP client (HttpBackend, BackendClient, ActivityPostResult)
├── tms/
│   └── payload.py              # Pydantic AddCarrierActivity contract & builder
├── observability/              # [NEW - split from core/diagnostics.py] Zero-upward-dependency tracing & diagnostics
│   ├── tracing.py              # CANONICAL_STEPS, traced_step
│   ├── crash_hooks.py          # install_exception_hooks, setup_asyncio_exception_handler, StderrTee
│   ├── env_report.py           # get_environment_report, log_environment_report, mask_proxy_url
│   └── artifacts.py            # save_failure_artifacts, check_block_page
├── browser/                    # Playwright-only browser layer
│   ├── base.py                 # BrowserConfig (Playwright + stealth), BrowserSession ABC, BrowserProvider ABC, CapturedResponse
│   ├── factory.py              # make_provider() -> PlaywrightProvider
│   ├── playwright_provider.py  # PlaywrightProvider (launch, context, stealth, listeners)
│   ├── playwright_session.py   # [NEW - split from playwright_provider.py] _PWSession (DOM + capture_all)
│   ├── discovery.py            # [NEW - split from playwright_provider.py] _DISCOVER_JS heuristic
│   └── session_utils.py        # session_key, DEFAULT_CONSENT_SELECTORS, resolve_headless()
├── core/                       # Carrier-agnostic orchestration
│   ├── exceptions.py           # ChallengeError, ScrapeConfigError
│   ├── services.py             # Services DI container
│   ├── intake.py               # build_jobs()
│   ├── runner.py               # Runner (scheduling, concurrency, per-carrier locks)
│   ├── publisher.py            # publish_batch()
│   ├── intervention.py         # InterventionQueue (webhook alerting)
│   └── scrape_log.py           # log_scrape_and_tms(), json_preview(), extracted_summary()
├── carriers/                   # Self-contained carrier plugins + unified registry
│   ├── base.py                 # BaseCarrier, CarrierDefinition
│   ├── registry.py             # CarrierRegistry, BUILTIN_CARRIERS, carrier_registry (+ match_config)
│   ├── shared/
│   │   ├── browser_actions.py  # Opt-in DOM/input/capture helpers
│   │   ├── parsing.py          # Pure JSON path, datetime, timezone, status, PRO helpers
│   │   └── recaptcha.py        # Opt-in reCAPTCHA challenge helper
│   ├── estes/                  # config.py, scraper.py, mapper.py
│   ├── fedex/                  # config.py, scraper.py, mapper.py
│   ├── forward_air/            # config.py, scraper.py, mapper.py
│   └── saia/                   # config.py, scraper.py, mapper.py
└── tools/
    └── diagnose.py             # Standalone steps 1-7 diagnostic CLI
scripts/
└── probe.py                    # Live single-PRO / --listen probe CLI
```

### File Mapping Summary
- **Unchanged locations:** `app/main.py`, `app/settings.py`, `app/models.py`, `app/backend/client.py`, `app/tms/payload.py`, `app/core/{exceptions,services,intake,runner,publisher,intervention,scrape_log}.py`, `app/carriers/{base,registry}.py`, `app/carriers/shared/*`, `app/carriers/{estes,fedex,forward_air,saia}/*`, `app/tools/diagnose.py`, `scripts/probe.py`.
- **Split:** `app/core/diagnostics.py` → `app/observability/{tracing,crash_hooks,env_report,artifacts}.py`; `app/browser/playwright_provider.py` → `playwright_provider.py` + `playwright_session.py` + `discovery.py`.
- **Removed / Updated:** Remove `patchright` from `pyproject.toml`, `requirements.txt`, `app/browser/*`, `app/carriers/*/config.py`, `app/core/diagnostics.py`; fix or remove stale `app/runtime/tools/validate_estes_payload.py`.

---

## 7. Prioritized Implementation Roadmap

### Phase 1: Fix Latent Bugs & Remove `patchright` (Playwright-Only)
- **Affected files:** `pyproject.toml`, `requirements.txt`, `app/browser/base.py`, `app/browser/factory.py`, `app/browser/playwright_provider.py`, `app/carriers/{fedex,forward_air,saia}/config.py`, `app/carriers/fedex/scraper.py`, `app/core/diagnostics.py`, `tests/carriers/test_carrier_contracts.py`, `tests/core/test_core.py`.
- **Changes:**
  1. Replace `session.wait_for_timeout(1.5)` with `asyncio.sleep(1.5)` in `app/carriers/fedex/scraper.py:194`.
  2. Replace `BrowserConfig.engine` with `stealth: bool = True` (or `engine: Literal["playwright"] = "playwright"` + `stealth: bool = True`).
  3. Remove `patchright` imports/branches in `factory.py`, `playwright_provider.py`, `diagnostics.py`, `pyproject.toml`, and `requirements.txt`.
  4. Update `FEDEX_CONFIG`, `FORWARD_AIR_CONFIG`, and `SAIA_CONFIG` to use Playwright + `channel="chrome"` + `stealth=True`.
- **Risks:** `fedex`, `forward_air`, and `saia` anti-bot detection behavior under `playwright` + `playwright-stealth` vs `patchright` must be verified against live sites.
- **Validation:** Run `pytest`, then run `python -m app.tools.diagnose --carrier <CODE> --headed` and `python scripts/probe.py <client> <carrier> <pro> --headed` for FedEx, Forward Air, and Saia.

### Phase 2: Break Circular & Upward Dependencies (`app/observability/`)
- **Affected files:** `app/core/diagnostics.py` (split into `app/observability/*`), `app/logging_setup.py`, `app/browser/playwright_provider.py`, `app/carriers/base.py`, `app/carriers/*/scraper.py`, `app/core/runner.py`, `app/tools/diagnose.py`, `tests/core/test_diagnostics.py`.
- **Changes:**
  1. Create `app/observability/{tracing,crash_hooks,env_report,artifacts}.py` from `app/core/diagnostics.py`.
  2. Update `app/logging_setup.py` to import `StderrTee` / `install_exception_hooks` from `app/observability/crash_hooks.py` (breaking the `logging_setup ↔ diagnostics` cycle).
  3. Update `app/browser/playwright_provider.py` to import `traced_step` from `app/observability/tracing.py` (eliminating `browser → core`).
  4. Move `resolve_headless()` into `app/browser/session_utils.py` and use it across `runner.py`, `playwright_provider.py`, `env_report.py`, and `recaptcha.py`.
- **Risks:** Low; `tests/core/test_diagnostics.py` imports symbols directly from `app.core.diagnostics` — keep a thin deprecation re-export or update test imports.
- **Validation:** `pytest` passes; verify zero circular imports via `python -c "import app.main"`.

### Phase 3: Split `playwright_provider.py` & Formalize `BrowserSession` Contract
- **Affected files:** `app/browser/base.py`, `app/browser/playwright_provider.py`, `app/browser/playwright_session.py`, `app/browser/discovery.py`.
- **Changes:**
  1. Extract `_DISCOVER_JS` into `app/browser/discovery.py` and `_PWSession` into `app/browser/playwright_session.py`.
  2. Declare `set_input_value()` and `wait_ready()` with default implementations on `BrowserSession` in `app/browser/base.py` instead of relying on `getattr` duck-typing.
- **Risks:** Low; internal refactor preserving `BrowserProvider` / `BrowserSession` public signatures.
- **Validation:** `pytest` passes; `diagnose` CLI steps 1–7 pass.

### Phase 4: Consolidate Carrier & CLI Duplication + Cleanup
- **Affected files:** `app/carriers/registry.py`, `app/carriers/base.py`, `app/carriers/shared/{browser_actions,parsing}.py`, `app/carriers/{estes,fedex,forward_air,saia}/{config,scraper,mapper}.py`, `app/main.py`, `app/tools/diagnose.py`, `scripts/probe.py`, `app/runtime/tools/validate_estes_payload.py`.
- **Changes:**
  1. Add `CarrierRegistry.match_config(...)` and replace duplicate matching loops in `app/main.py`, `app/tools/diagnose.py`, and `scripts/probe.py`.
  2. Extract `capture_matching_responses(...)` into `shared/browser_actions.py` and `compose_city_state`, `compose_date_time`, `infer_status_from_events` into `shared/parsing.py`.
  3. Unify `save_failure_artifacts` and `save_diagnostic` so `BaseCarrier._record_failure` writes one clean artifact set.
  4. Remove unused `CarrierLimits` (if confirmed unnecessary) and either update or remove `app/runtime/tools/validate_estes_payload.py`.
  5. Update `README.md` to document `fedex/` alongside `estes/`, `saia/`, and `forward_air/` and reflect Playwright-only configuration.
- **Risks:** Medium; modifying `scraper.py` and `mapper.py` across 4 carriers requires full unit + fixture regression testing.
- **Validation:** Full `pytest` suite (`tests/carriers/` and `tests/core/`) passes with zero regressions, plus `python -m app.main run-once --force --dry-run`.
