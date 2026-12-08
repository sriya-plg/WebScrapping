# Codebase Modularization Plan

This document provides a concrete, code-level modularization plan for the `WebScrapping` repository based on direct inspection of every source, configuration, script, and test file. No source files were modified during this analysis.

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
   - `app/browser/playwright_provider.py` (627 lines) mixes browser/driver lifecycle (`PlaywrightProvider`), session DOM interaction (`_PWSession`), JS search-box & login-form discovery (`_DISCOVER_JS`, `_DISCOVER_LOGIN_JS` with duplicated JS helpers), and network JSON capture (`capture_all`).
   - `app/carriers/base.py` (539 lines) mixes declarative config models, batch execution/retry orchestration, login handoff, block detection, and dual diagnostic artifact saving.
4. **Duplicated Logic Across Modules**:
   - Carrier/client config resolution is duplicated across `app/main.py`, `app/tools/diagnose.py`, and `scripts/probe.py`.
   - Headless/display environment resolution (`BROWSER_HEADLESS`, `HEADLESS`, `DISPLAY`, `WAYLAND_DISPLAY`) is duplicated in 4 places (`app/core/runner.py`, `app/browser/playwright_provider.py`, `app/core/diagnostics.py`, `app/carriers/shared/recaptcha.py`).
   - Block-page marker lists are duplicated in `app/browser/base.py` (`DEFAULT_BLOCK_MARKERS`) and `app/core/diagnostics.py` (`BLOCK_PAGE_MARKERS`).
   - Steps 8–12 scraping boilerplate (`resolve_tracking_controls`, `wait_before_submit`, `capture_all`, `looks_blocked`, `check_not_found_markers`, `TimeoutError` logging) is repeated across all four carrier `scraper.py` modules.
   - Mapper helpers (`_compose_city_state`, event-level status fallback loop, date+time composition) are repeated across `mapper.py` files.
   - `_DISCOVER_JS` and `_DISCOVER_LOGIN_JS` in `app/browser/playwright_provider.py` duplicate the same `vis` and `css` selector-generation JS helpers.
5. **Credential Decryption & Secret-Handling Gaps (`app/backend/credentials.py`)**:
   - `app/backend/credentials.py` (141 lines) cleanly encapsulates `.NET`-compatible PyCryptodome DES-CBC decryption (`DesCredentialResolver`, `IdentityCredentialResolver`, `CredentialResolver` protocol), and `app/backend/client.py` decrypts carrier usernames/passwords in memory before passing them to `app/carriers/shared/login.py`.
   - However, `SECRET_KEY` (or the configured `credentials_key_env`) is neither matched by `app/logging_setup.py`'s regex redaction `_PATTERN` nor registered via `register_secret()`.
   - `HttpBackend.get_carrier_configs()` collapses typed `CredentialDecryptionError` subclasses (`MissingKeyError`, `InvalidKeyError`, `InvalidCiphertextError`) together with Pydantic validation errors into a single generic `BackendSchemaError`, obscuring misconfigured key errors during triage.
   - `make_credential_resolver()` hardcodes `des` / `identity` branches instead of using a small resolver registry map (making future migration from legacy DES to AES-GCM/KMS less clean).
6. **Dead Code & Interface Drift**:
   - `CarrierLimits` (`app/carriers/base.py`) is defined and populated in all four carrier configs but never read at runtime.
   - `_PWSession` implements `set_input_value()` and `wait_ready()` which are accessed via `getattr()` instead of being declared on `BrowserSession`.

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
   - **Structure:** Module-level `_SECRETS: set[str]` populated by `register_secret(value)` and consumed by `redact(text)`, paired with regex `_PATTERN` for key/value log scrubbing.
   - **Consumers:** `app/backend/client.py` (registers encrypted and decrypted `user_name` and `password`), `app/core/runner.py` (registers `job.carrier.password`), `app/core/diagnostics.py` (imports `redact`).
   - **Recommended Reorganization:** Keep `redact()` / `register_secret()` in `app/logging_setup.py` (or extract into a tiny zero-dependency `app/observability/redaction.py`), remove `logging_setup.py`'s reverse import of `app.core.diagnostics`, extend `_PATTERN` to cover `secret[_-]?key`, and register the resolved decryption key (`SECRET_KEY`) on load.

3. **Credential Resolver Factory (`app/backend/credentials.py`)**:
   - **Structure:** Defines `CredentialResolver` Protocol, `IdentityCredentialResolver`, `DesCredentialResolver` (PyCryptodome DES-CBC + PKCS7 matching `.NET EncryptDES`/`DecryptDES`), sanitized exception hierarchy (`CredentialDecryptionError`, `MissingKeyError`, `InvalidKeyError`, `InvalidCiphertextError`), and `make_credential_resolver()`.
   - **Consumers:** `app/backend/client.py` (`HttpBackend.__init__` and `get_carrier_configs`), `app/backend/__init__.py`, `tests/core/test_credentials.py`.
   - **Recommended Reorganization:** Keep `app/backend/credentials.py` as the single owner of credential decryption (zero dependencies on `browser`, `carriers`, or `core`), replace the `if/elif` dispatch in `make_credential_resolver()` with a lightweight resolver registry dict (`{"identity": ..., "des": ...}`) for clean extensibility (e.g., future AES-GCM or KMS resolvers), and validate unknown resolver names explicitly instead of silently falling back to `IdentityCredentialResolver`.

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
  app/carriers/shared/login.py        ──[!]──>  app/core/exceptions.py
```

- **`app/logging_setup.py` ↔ `app/core/diagnostics.py`**: `logging_setup.py` imports `install_exception_hooks` and `StderrTee` inside `setup_logging()` / `run_file_logger()` (wrapped in `try/except`), while `diagnostics.py` imports `redact` from `logging_setup.py` at top level.
- **`app/browser/playwright_provider.py` → `app/core/diagnostics.py`**: The low-level browser driver imports `traced_step` from `app/core/diagnostics.py`. Browser layer should not depend on `app/core/`.
- **`app/carriers/*` ↔ `app/core/*`**: `runner.py` (in `core`) orchestrates `BaseCarrier` (in `carriers`), while `BaseCarrier`, `shared/login.py`, `shared/recaptcha.py`, and all four carrier scrapers import `traced_step`, `save_failure_artifacts`, `check_block_page`, and `ChallengeError` from `app/core/`.

**Resolution:** Move cross-cutting primitives (`traced_step`, `check_block_page`, `save_failure_artifacts`, crash hooks, env report) into `app/observability/` and move shared exceptions (`ChallengeError`, `ScrapeConfigError`) to a root-level `app/exceptions.py` (with re-exports in `app/core/exceptions.py` during transition) so dependency flow is strictly acyclic:
`app/main.py` → `app/core/` → `app/carriers/` → `app/browser/` → `app/observability/` & `app/exceptions.py` (and `app/models.py`, `app/tms/`, `app/backend/`).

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

1. **`CarrierLimits` (`app/carriers/base.py:46-56`)**: Defined on `CarrierDefinition` and configured on all 4 carriers, but never read by `Runner`, `BaseCarrier`, or any scraper. Either remove it or wire retry/concurrency if intended; if unused, removing it eliminates dead schema.
2. **Unused `BaseCarrier.build_activity_payload` vs per-carrier wrappers**: Each carrier `mapper.py` defines `build_<carrier>_activity` which simply forwards to `app.tms.payload.build_activity_payload` with 2–3 boolean flags, and each `scraper.py` overrides `build_activity_payload` to call that wrapper. Keeping a declarative `activity_options` dict/dataclass on `CarrierDefinition` (or keeping the thin function if preferred) removes 4 identical override methods.
3. **Interface Drift on `BrowserSession` (`app/browser/base.py`)**: `_PWSession` implements `set_input_value()` and `wait_ready()`, which are called via `getattr(session, ...)` in `app/carriers/shared/browser_actions.py` instead of being declared as optional/default methods on `BrowserSession` ABC.
4. **Coarse Decryption Error Handling (`app/backend/client.py:165-169`)**: `get_carrier_configs()` catches broad `Exception` and converts both schema errors and `CredentialDecryptionError` subclasses into `BackendSchemaError`, hiding actionable `MissingKeyError` / `InvalidKeyError` diagnostics.

---

## 5. Code-Level Modularization Recommendations

### 5.1 Split `app/core/diagnostics.py` (553 lines → 4 focused modules)
- **`app/observability/tracing.py`**: `CANONICAL_STEPS`, `traced_step`. Zero dependencies on `browser`, `carriers`, or `backend`.
- **`app/observability/crash_hooks.py`**: `install_exception_hooks`, `setup_asyncio_exception_handler`, `StderrTee`.
- **`app/observability/env_report.py`**: `get_environment_report`, `format_environment_report_text`, `log_environment_report`, `get_chromium_executable_path`, `get_package_version`, `check_directory_writable`, `get_free_disk_space_gb`, `mask_proxy_url`. Also report `pycryptodome` version, active `credential_resolver` name, and whether `credentials_key_env` is set (boolean only—never the value).
- **`app/observability/artifacts.py`**: `save_failure_artifacts`, `check_block_page` (importing `DEFAULT_BLOCK_MARKERS` from `app/browser/base.py`, merging `save_diagnostic` from `browser_actions.py`).
*(Note: Keep re-exports in `app/core/diagnostics.py` during transition if needed by existing callers/tests, then remove once callers are updated.)*

### 5.2 Split `app/browser/playwright_provider.py` (627 lines → 3 focused modules)
- **`app/browser/playwright_provider.py`**: `PlaywrightProvider` (driver startup, browser launch, CDP port, context creation, `_apply_stealth`, `_attach_page_listeners`, `close`).
- **`app/browser/playwright_session.py`**: `_PWSession` (DOM interactions, `set_input_value`, `wait_ready`, `capture_all`, `looks_blocked`, `save_state`, `close`).
- **`app/browser/discovery.py`**: `_DISCOVER_JS` and `_DISCOVER_LOGIN_JS` heuristics (deduplicating the shared `vis` / `css` JS helpers), with `DEFAULT_CONSENT_SELECTORS` and `resolve_headless` in `session_utils.py`.

### 5.3 Slim `app/carriers/base.py` (539 lines)
- Move `BaseCarrier._record_failure` artifact/error formatting and `track_batch` chunk/retry orchestration cleanly; keep `CarrierDefinition` and `BaseCarrier` focused on the carrier contract (`scrape_chunk`, `parse_response`, `build_activity_payload`, `classify_raw`).
- Remove unused `CarrierLimits` (or document/wire it if a circuit breaker is actually desired).

### 5.4 Harden & Modularize Credential Decryption (`app/backend/credentials.py` + `client.py`)
- **Keep `app/backend/credentials.py` focused and dependency-free:** It already cleanly isolates `.NET`-compatible DES-CBC + PKCS7 decryption (`DesCredentialResolver`), passthrough (`IdentityCredentialResolver`), and the `CredentialResolver` Protocol.
- **Resolver registry & strict validation:** Replace `if/elif` branching in `make_credential_resolver()` with a `RESOLVERS: dict[str, ...]` registry (`"identity"`, `"des"`) and raise `ValueError` on unknown explicit `CREDENTIAL_RESOLVER` values instead of silently falling back to `IdentityCredentialResolver`. This makes adding future algorithms (e.g., `aes_gcm` when the backend migrates off DES) a one-entry extension.
- **Separate decryption errors from schema errors in `HttpBackend.get_carrier_configs()`:** Let `CredentialDecryptionError` (`MissingKeyError`, `InvalidKeyError`, `InvalidCiphertextError`) propagate as a distinct, already-sanitized error (or wrap in a dedicated `BackendCredentialError(BackendError)`) rather than conflating it with Pydantic `ValidationError` under `BackendSchemaError`.
- **Close the `SECRET_KEY` redaction gap:** Register the resolved decryption key value with `register_secret()` when loaded (in `settings.py` / `credentials.py`) and add `secret[_-]?key` to `app/logging_setup.py`'s `_PATTERN`.
- **Keep `app/carriers/shared/login.py` credential-agnostic:** `login.py` should continue accepting already-decrypted `user_name` + `SecretStr` password from `BaseCarrier` without ever importing `app.backend.credentials`.

### 5.5 Extract Common Carrier Scraping & Mapping Helpers
- In **`app/carriers/shared/browser_actions.py`**: Add `capture_matching_responses(session, action, pattern, *, timeout_s, idle_window_s, block_markers, not_found_markers, pros, until=None)` to eliminate the 30-line duplicated Step 11 block across `estes`, `fedex`, `forward_air`, and `saia`.
- In **`app/carriers/shared/parsing.py`**: Add `compose_city_state()`, `compose_date_time()`, and `infer_status_from_events()` to remove duplication across all four `mapper.py` files.

### 5.6 Clean Up `app/logging_setup.py`
- Remove the `try/except` reverse import of `app.core.diagnostics` (`install_exception_hooks`, `StderrTee`). Instead, let `app/main.py` (and `app/tools/diagnose.py`) explicitly call `install_exception_hooks()` during startup, or import `StderrTee` from `app/observability/crash_hooks.py` (which has no dependency on `logging_setup.py`).

---

## 6. Proposed Folder Structure & File Mapping

This structure preserves the existing three-pillar layout without introducing unnecessary wrappers or deep nesting:

```text
main.py                         # Compatibility root entry point delegating to app.main
app/
├── main.py                     # CLI entry point (run-once, daemon, assist)
├── settings.py                 # Env-driven AppSettings, BackendSettings, ScheduleSettings, AlertSettings + .env loader
├── models.py                   # Core domain models (CarrierConfig, ShipmentRef, TrackingJob, TrackingResult, ScrapeBatchResult)
├── exceptions.py               # [NEW - moved from core/exceptions.py] ChallengeError, ScrapeConfigError (breaks carriers -> core)
├── logging_setup.py            # Structured JSON/Console formatters, secret redaction (+ secret_key), run_file_logger
├── backend/
│   ├── client.py               # PLG HTTP client (HttpBackend, BackendClient, ActivityPostResult)
│   └── credentials.py          # In-memory credential decryption (CredentialResolver, DesCredentialResolver, IdentityCredentialResolver, resolver registry)
├── tms/
│   └── payload.py              # Pydantic AddCarrierActivity contract & builder
├── observability/              # [NEW - split from core/diagnostics.py] Zero-upward-dependency tracing & diagnostics
│   ├── tracing.py              # CANONICAL_STEPS, traced_step
│   ├── crash_hooks.py          # install_exception_hooks, setup_asyncio_exception_handler, StderrTee
│   ├── env_report.py           # get_environment_report (+ pycryptodome & resolver status), log_environment_report, mask_proxy_url
│   └── artifacts.py            # save_failure_artifacts, check_block_page
├── browser/                    # Playwright-only browser layer
│   ├── base.py                 # BrowserConfig (Playwright + stealth), BrowserSession ABC, BrowserProvider ABC, CapturedResponse
│   ├── factory.py              # make_provider() -> PlaywrightProvider
│   ├── playwright_provider.py  # PlaywrightProvider (launch, context, stealth, listeners)
│   ├── playwright_session.py   # [NEW - split from playwright_provider.py] _PWSession (DOM + capture_all)
│   ├── discovery.py            # [NEW - split from playwright_provider.py] _DISCOVER_JS & _DISCOVER_LOGIN_JS heuristics
│   └── session_utils.py        # session_key, DEFAULT_CONSENT_SELECTORS, resolve_headless()
├── core/                       # Carrier-agnostic orchestration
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
│   │   ├── login.py            # Shared portal login orchestration (consumes decrypted credentials)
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
- **Unchanged locations:** `main.py`, `app/main.py`, `app/settings.py`, `app/models.py`, `app/backend/{client,credentials}.py`, `app/tms/payload.py`, `app/core/{services,intake,runner,publisher,intervention,scrape_log}.py`, `app/carriers/{base,registry}.py`, `app/carriers/shared/{browser_actions,login,parsing,recaptcha}.py`, `app/carriers/{estes,fedex,forward_air,saia}/*`, `app/tools/diagnose.py`, `scripts/probe.py`.
- **Moved / Split:** `app/core/exceptions.py` → `app/exceptions.py`; `app/core/diagnostics.py` → `app/observability/{tracing,crash_hooks,env_report,artifacts}.py`; `app/browser/playwright_provider.py` → `playwright_provider.py` + `playwright_session.py` + `discovery.py`.
- **Removed / Updated:** Remove `patchright` from `pyproject.toml`, `requirements.txt`, `app/browser/*`, `app/carriers/*/config.py`, `app/observability/env_report.py`.

---

## 7. Scaling Architecture for 50+ Carrier Onboarding

Because this platform is designed to onboard **50+ carriers** cleanly without accumulating merge conflicts or core-code churn, every refactor follows these scalability invariants:

1. **Zero-Touch Carrier Registration (Auto-Discovery)**: `CarrierRegistry` automatically discovers carrier packages under `app/carriers/<carrier>/` (scanning for `BaseCarrier` subclasses) instead of requiring manual edits to a hardcoded `BUILTIN_CARRIERS` list. Onboarding carrier #5 through #50 is strictly additive: create `app/carriers/<carrier>/{__init__,config,scraper,mapper}.py` + `tests/carriers/<carrier>/` with **zero edits** to `app/core/`, `app/browser/`, `app/backend/`, or `app/carriers/registry.py`.
2. **Strict Unidirectional Dependencies**: `carriers/*` never imports from `core/*`, and `browser/*` never imports from `core/*` or `carriers/*`. Shared exceptions live in `app/exceptions.py`, and tracing/diagnostics live in `app/observability/`.
3. **Opt-In Shared Primitives (No Rigid Mega-Wrappers)**: Common building blocks (`shared/browser_actions.py`, `shared/login.py`, `shared/parsing.py`, `shared/recaptcha.py`) stay small and composable so each carrier can override quirks (Shadow DOM, multi-step login, custom JSON schemas) without fighting a monolithic base class.
4. **Automatic Contract Enforcement**: `tests/carriers/test_carrier_contracts.py` automatically tests every discovered carrier in `carrier_registry` (unique codes/aliases, valid `CarrierDefinition`, `parse_response`, and `build_activity_payload` Pydantic schema compliance).
5. **Credential-Agnostic Carriers**: `app/backend/credentials.py` decrypts and redacts backend credentials in memory before carriers ever run; carriers simply receive ready-to-use `CarrierConfig` objects and opt into `shared/login.py` when a portal requires authentication.

---

## 8. Prioritized Implementation Roadmap

### Phase 1: Harden Credential Decryption & Secret Redaction (Zero Live-Scrape Risk)
- **Affected files:** `app/backend/credentials.py`, `app/backend/client.py`, `app/backend/__init__.py`, `app/logging_setup.py`, `app/settings.py`, `tests/core/test_credentials.py`.
- **Changes:**
  1. Add `secret[_-]?key` to `app/logging_setup.py` redaction `_PATTERN` and register the loaded `SECRET_KEY` value via `register_secret()`.
  2. Convert `make_credential_resolver()` to a `CREDENTIAL_RESOLVERS` registry map (`"identity"`, `"des"`) with explicit `ValueError` validation on unknown resolver names (ready for future AES-GCM / KMS migration).
  3. Separate `BackendCredentialError` (wrapping sanitized `CredentialDecryptionError`) from `BackendSchemaError` in `HttpBackend.get_carrier_configs()` so misconfigured keys fail fast with clear, secret-free diagnostics.
- **Validation:** `pytest tests/core/test_credentials.py tests/core/test_login.py`.

### Phase 2: Break Circular & Upward Dependencies (`app/observability/` + `app/exceptions.py`)
- **Affected files:** `app/core/diagnostics.py` (split into `app/observability/*`), `app/core/exceptions.py` (moved to `app/exceptions.py`), `app/logging_setup.py`, `app/browser/playwright_provider.py`, `app/browser/session_utils.py`, `app/carriers/base.py`, `app/carriers/shared/{login,recaptcha}.py`, `app/carriers/*/scraper.py`, `app/core/runner.py`, `app/tools/diagnose.py`, `tests/core/test_diagnostics.py`.
- **Changes:**
  1. Split `app/core/diagnostics.py` into `app/observability/{tracing,crash_hooks,env_report,artifacts}.py`, adding `pycryptodome` version and non-secret credential resolver status to `env_report.py`.
  2. Move `ChallengeError` and `ScrapeConfigError` to `app/exceptions.py` (keeping thin re-exports in `app/core/exceptions.py` and `app/core/diagnostics.py` only if needed by external callers) so `carriers/` and `browser/` have zero upward imports into `app/core/`.
  3. Update `app/logging_setup.py` to import `StderrTee` / `install_exception_hooks` from `app/observability/crash_hooks.py`.
  4. Move `resolve_headless()` into `app/browser/session_utils.py` and use it across `runner.py`, `playwright_provider.py`, `env_report.py`, and `recaptcha.py`.
- **Validation:** `pytest` passes; verify zero circular imports via `python -c "import app.main"`.

### Phase 3: Split `playwright_provider.py` & Formalize `BrowserSession` Contract
- **Affected files:** `app/browser/base.py`, `app/browser/playwright_provider.py`, `app/browser/playwright_session.py`, `app/browser/discovery.py`.
- **Changes:**
  1. Extract `_DISCOVER_JS` and `_DISCOVER_LOGIN_JS` into `app/browser/discovery.py` (deduplicating shared `vis` / `css` JS helpers) and `_PWSession` into `app/browser/playwright_session.py`.
  2. Declare `set_input_value()` and `wait_ready()` with default implementations on `BrowserSession` in `app/browser/base.py` instead of relying on `getattr` duck-typing.
- **Validation:** `pytest` passes.

### Phase 4: 50-Carrier Auto-Discovery, Shared Helpers & Cleanup
- **Affected files:** `app/carriers/registry.py`, `app/carriers/__init__.py`, `app/carriers/base.py`, `app/carriers/shared/parsing.py`, `app/carriers/{estes,fedex,forward_air,saia}/mapper.py`, `app/main.py`, `app/tools/diagnose.py`, `scripts/probe.py`.
- **Changes:**
  1. Add automatic package discovery (`discover_carriers()`) and `CarrierRegistry.match_config(...)` in `app/carriers/registry.py`, replacing duplicate carrier/client matching loops in `app/main.py`, `app/tools/diagnose.py`, and `scripts/probe.py`.
  2. Extract pure mapper helpers (`compose_city_state`, `compose_date_time`, `infer_status_from_events`) into `app/carriers/shared/parsing.py` and reuse across carrier mappers.
  3. Keep `CarrierLimits` ready for multi-carrier rate-limiting/circuit-breaking (or document clearly), and avoid heavy rigid scraper wrappers so each of the 50 carriers can evolve independently.
- **Validation:** Full `pytest` suite passes with zero regressions.

### Phase 5 (Gated on Live Verification): Playwright-Only Standardization (`patchright` Removal)
- **Affected files:** `pyproject.toml`, `requirements.txt`, `app/browser/{base,factory,playwright_provider}.py`, `app/carriers/{fedex,forward_air,saia}/config.py`, `app/observability/env_report.py`, `tests/carriers/test_carrier_contracts.py`, `tests/core/test_core.py`.
- **Changes:** Only after live verification confirms FedEx, Forward Air, and Saia pass anti-bot checks under `playwright` + `playwright-stealth` + `channel="chrome"`, replace `BrowserConfig.engine` with `stealth: bool = True` and remove `patchright`.
- **Validation:** Live `diagnose` + `probe` on FedEx, Forward Air, and Saia, followed by full `pytest`.
