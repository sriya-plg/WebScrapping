# Carrier-Based Freight Tracking Scraper

Backend-driven freight tracking scraper organized around **3 clean pillars**:

1. **Backend (`app/backend/`)** — Fetches active carrier configurations and pending shipments from the PLG backend API and posts `AddCarrierActivity` updates.
2. **Carriers (`app/carriers/<carrier>/`)** — Self-contained per-carrier packages (`estes/`, `saia/`, `forward_air/`) that own their typed config, browser scraping workflow, and pure Python JSON mapping.
3. **TMS Payload (`app/tms/payload.py`)** — Strictly typed Pydantic models (`CarrierActivityPayload`, `CarrierActivityEvent`) enforcing every `AddCarrierActivity` contract invariant.

There is **no local database**, **no YAML mapping DSL**, and **no global login layer**. Tracking URLs, `billTo`, active state, and processing cadence remain backend-owned.

## Architecture

```text
app/
├── backend/         # PLG HTTP client (configs, shipments, AddCarrierActivity)
├── tms/             # Pydantic TMS payload contract (AddCarrierActivity)
├── carriers/
│   ├── base.py      # BaseCarrier lifecycle template & typed CarrierDefinition
│   ├── registry.py  # Single carrier lookup by code & aliases
│   ├── shared/      # Opt-in helpers (browser actions, reCAPTCHA, parsing)
│   ├── estes/       # config.py, scraper.py, mapper.py
│   ├── saia/        # config.py, scraper.py, mapper.py
│   └── forward_air/ # config.py, scraper.py, mapper.py
├── browser/         # Playwright (+stealth) and Patchright provider
├── core/            # Carrier-agnostic runner, intake, publisher, diagnostics, alerts
└── tools/           # Browser lifecycle diagnostic CLI
```

## Browser Engine & Concurrency

- **Playwright + `playwright-stealth`** (Estes) and **Patchright** (Saia, Forward Air) open the live carrier site and intercept JSON network responses.
- Browsers run **one at a time (`MAX_CONCURRENT_CARRIERS=1`)** by default, and headed mode always stays sequential. When running headless, bounded concurrency can be increased via `MAX_CONCURRENT_CARRIERS`, with per-carrier locks ensuring two accounts for the same carrier never run simultaneously.

## Run

```powershell
# One scrape cycle; `--force` ignores the process-local frequency gate
python -m app.main run-once --force

# Restrict to one carrier (backend carrier code or alias)
python -m app.main run-once --force --carrier SAI001
python -m app.main run-once --force --carrier ESTE03
python -m app.main run-once --force --carrier FORW-LTL

# Dry run (scrape and validate TMS payloads without posting)
python -m app.main run-once --force --dry-run

# Recurring daemon
python -m app.main daemon

# Headed browser session for manual anti-bot challenge handling
python -m app.main assist SAI001 --client 134034

# Browser lifecycle diagnostic (steps 1-7)
python -m app.tools.diagnose --carrier SAI001 --headed

# Live single-PRO probe
python scripts/probe.py calix estes 1234567890 --headed
```

## Adding a New Carrier

1. Create `app/carriers/<carrier>/` with:
   - `config.py` — Typed `CarrierDefinition` subclass (code, aliases, browser engine, selectors, delays, status map). Never hardcode `trackingUrl`, `billTo`, or credentials.
   - `scraper.py` — `BaseCarrier` subclass implementing `scrape_chunk()` (using opt-in helpers from `app/carriers/shared/`).
   - `mapper.py` — Pure Python `parse_<carrier>_response()` and `build_<carrier>_activity()` returning a validated `CarrierActivityPayload`.
   - `__init__.py` — Export the carrier class.
2. Register the class in `BUILTIN_CARRIERS` inside [app/carriers/registry.py](app/carriers/registry.py).
3. Add unit tests and fixtures under `tests/carriers/<carrier>/`.
