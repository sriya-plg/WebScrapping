# PLG Carrier Freight Tracking Web Scraping Service (SAIA, ESTES & Forward Air)
## Complete Content Matter & Reusable Prompts for Documentation (SDD) and Executive Briefing PPT

> **Direct Ready-to-Use Office Deliverables Already Generated:**
> - **Word System Design Document (`.docx`):** `docs/PLG_Carrier_WebScraping_System_Design_Document.docx` (includes custom embedded Figures 1, 2, and 3 + Seanergy.ai cover page)
> - **PowerPoint Executive Briefing (`.pptx`):** `docs/PLG_Carrier_WebScraping_Executive_Briefing.pptx` (10 editable 16:9 widescreen slides matching the PACCAR / CoreData PLG template)

Use the prompts and structured matter below if you also want to send your reference PACCAR/CoreData files to another AI tool (ChatGPT, Claude, Copilot, Gamma, Canva, or Google Slides) to customize, restyle, or regenerate either deliverable.

---

## PART 1 — Copy-Paste Prompt to Generate the System Design Document (Word / `.docx`)

```text
Using the attached PACCAR / CoreData "PLG SERVICES SYSTEM DESIGN DOCUMENT" files as the exact formatting, branding (Seanergy.ai header, Pegasus Logistics Group cover box, Version: 01, By: Usha Kiran Alluri), section structure, and diagram visual style reference, create a complete System Design Document (.docx) with 3 architecture diagrams (Figure 1, Figure 2, Figure 3) for the **PLG Carrier Freight Tracking Web Scraping Service** covering the three integrated freight carriers: **ESTES Express Lines (ESTE03)**, **SAIA LTL Freight (SAI001)**, and **Forward Air (FORW-LTL)**.

Use the verified technical architecture and facts below (do NOT invent SQL databases, YAML DSLs, or direct WEBPORTAL/AIRTRAK DB connections):

### Document Metadata
- Header Brand: Seanergy.ai ("Empower. Seamless. Charge.")
- Banner Title: PLG SERVICES SYSTEM DESIGN DOCUMENT — Carrier Freight Tracking Web Scraping Service (SAIA, ESTES & Forward Air)
- Organization: PEGASUS LOGISTICS GROUP
- Version: 01
- Author: Usha Kiran Alluri

### Abstract & Architectural Core
- Runtime: Python 3.13+ asynchronous CLI & recurring daemon application (`app/main.py`: `run-once`, `daemon` defaulting to 3h interval, `assist` for manual headed anti-bot recovery).
- Three-Pillar Design:
  1. Backend Integration (`app/backend/client.py`): `httpx.AsyncClient` talking to PLG OrderEntry HTTPS REST APIs.
  2. Self-Contained Carrier Plugins (`app/carriers/{estes,saia,forward_air}/`): Each package owns `config.py` (typed Pydantic `CarrierDefinition`), `scraper.py` (`BaseCarrier` subclass), and `mapper.py` (pure Python JSON -> `TrackingResult` -> `CarrierActivityPayload`). Resolved via unified `CarrierRegistry` (`app/carriers/registry.py`).
  3. Strict Pydantic v2 TMS Contract (`app/tms/payload.py`): `CarrierActivityPayload` & `CarrierActivityEvent` with `extra="forbid"`, 50-char event `code` capping (prevents TMS HTTP 500), 2000-char `mlLog`/`mlError` limits, UTC ISO formatting, numeric `lat`/`long` defaults (0), and `mlStatus` (`2`=processing, `3`=success, `4`=failed/not found).
- Zero Local Database & Zero Direct SQL Coupling: PLG Backend API is the single source of truth for `trackingUrl`, `carrierCode`, `billTo`, `customerName`, `isActive`, `processingFrequency`, `processingDelay`, `searchBy`, and pending shipments, as well as duplicate/change detection. No YAML mapping DSL and no global carrier login layer (all 3 carriers track publicly).
- Network XHR/Fetch JSON Capture (NOT brittle DOM scraping): Playwright (+ `playwright-stealth`) and Patchright open live carrier portals and intercept real XHR/Fetch JSON payloads.

### Integrated Carrier Matrix (Include as a Dedicated Table)
1. **ESTES Express Lines (`ESTES` | Aliases: `EXLA`, `ESTE03`)**
   - Engine: Playwright + `playwright-stealth` (Chromium, `--disable-blink-features=AutomationControlled`).
   - Batch & Input: 20 PROs/batch; 10-digit PRO normalization; multiline textarea (`textarea:visible`) with `verify_tracking_input` to prevent merged/truncated lines; OneTrust consent dismissal.
   - Intercepted XHR APIs: `myestes-api.estes-express.com/shipmenttracking/history`, `cloudapi.estes-express.com/v1/shipments`.
   - Special Rules: Explicit `error.code == 50010` classified as `not_found`; GeoJSON `[lng, lat]` swapped to `(lat, long)` with origin/destination terminal fallback; flattens nested `movementHistory` + `statusHistory` with synthetic parent movement event and exact scan deduplication; preserves event timezone offsets; source-only `podDateTime`; includes `city`/`state`; `retry_missing_individually=True`.

2. **SAIA LTL Freight (`SAIA` | Aliases: `SAIA_LTL`, `SAI001`)**
   - Engine: Patchright (`channel="chrome"` with bundled Chromium fallback).
   - Batch & Input: 30 PROs/batch; 11-digit PRO normalization; `#trackingNumbers` with gradual human-like typing (`typing_delay_ms=250.0`, `inter_pro_delay_s=1.0`, `inter_batch_delay_s=4.0`).
   - Intercepted XHR APIs (Two-Phase): Phase 1 summary `/api/v1/tracking/find-by-pro-number` (unmatched PROs marked `not_found`) -> Phase 2 per-row click interception `/api/v1/tracking/find-full-details` (complete `history[]`, `deliveryInformation.signature`, `deliveryTime.to`, `totalPieces`, `totalWeight`).
   - Anti-Bot & reCAPTCHA: Built-in `handle_recaptcha()` clicks `#recaptcha-anchor`; detects `bframe` image challenges; waits up to 60s in headed/assist mode and persists session state (`chmod 0o600`), or immediately raises `ChallengeError` in headless mode (never falsely marking shipments `not_found`). `retry_missing_individually=False`; `include_city_state=True`.

3. **Forward Air (`FORWARDAIR` | Aliases: `FWDA`, `FORW-LTL`)**
   - Engine: Patchright (`channel="chrome"` with bundled Chromium fallback).
   - Batch & Input: 10 PROs/batch; preserves leading zeros; tag-chip input (`#fwrd-tracking-tags`, fill + Enter per PRO, 0.15s delay) + force-click `button.trk-shp-btn:has-text("Track Shipments")`; OneTrust consent dismissal.
   - Intercepted XHR API: `api-prod.forwardair.com/tracking/shipments` (`results[]` array matched by `AirbillNumber`).
   - Special Rules: Maps `Statuses[]` (`RecordDate`, `TimeZoneCode`, `AirportCode`, `StatusDescription`, `StatusCode`), `PodDate`, `PodSignedBy`; preserves local offsets & `podDateTime`; emits `airportCode`; US DST timezone fallback (`ET/CT/MT/PT`) without system `tzdata`; `retry_missing_individually=True`.

### PLG Backend API Endpoints Consumed (Include as Table)
- `GET` (configurable `GET`/`POST`) `/api/orderentry/GetCarrierConfigurationDetails` — Active carrier configs & runtime URLs/schedules.
- `POST` `/api/orderentry/GetCarrierShipmentDetails` — Body `{"billTo": int, "carrierCode": str}`; returns pending shipments (`housebill`, `proNumber`, `vendorId`, `serviceLevel`).
- `POST` `/api/orderentry/AddCarrierActivity` — 1 validated Pydantic `CarrierActivityPayload` per housebill; 3x exponential retries on 5xx/network errors (no retry on 4xx); inspects JSON body rejection flags (`isSuccess: false`, `success: false`, `isError: true`).

### Security, Concurrency, Error Handling, Testing & Observability
- Security: HTTPS/TLS 1.2+; Bearer token (`TRACKER_API_TOKEN`) + configurable `CARRIER_ACTIVITY_AUTH`; `.env`/env-only secrets; Pydantic `SecretStr`; `register_secret()` + regex redaction in logs (`password`, `token`, `authorization`, `cookie`, `csrf`, `api_key`, `cf_clearance`); `safe_url()`, `mask_proxy_url()`, `safe_error()`; browser storage state files written with `chmod 0o600`.
- Concurrency: `MAX_CONCURRENT_CARRIERS=1` default (auto-forced to `1` when headed); per-carrier `asyncio.Lock` prevents concurrent accounts from hitting the same carrier site simultaneously; `asyncio.Lock` single-run guard + process-local `processingFrequency` minute gate.
- Diagnostics & Error Handling: 13 canonical traced lifecycle steps (`traced_step`) with ms timing; global crash hooks (`sys`, `threading`, `asyncio`); per-run crash-safe `FlushFileHandler` logs (`logs/run_<ts>_<run_id>.log`) + `StdoutTee`/`StderrTee`; auto-captured failure artifacts (`screenshot.png`, `page.html`, `info.txt`, optional Playwright `trace.zip`); `POST_ERRORS_TO_TMS=false` safeguard; `InterventionQueue` webhook (`ALERT_WEBHOOK_URL`) with 6-hour deduplication on `ChallengeError`.
- Testing & Operator Tools: 54 automated `pytest` + `pytest-asyncio` tests across `tests/core/`, `tests/carriers/{estes,saia,forward_air}/`, and `tests/carriers/test_carrier_contracts.py`; standalone `python -m app.tools.diagnose` (Steps 1–7); live single-PRO `scripts/probe.py` & `--listen` XHR inspector; `--dry-run` validation.

### Required Diagrams (Match PACCAR / CoreData Pastel Rounded-Card Style)
- **Figure 1:** End-to-End System Architecture (Execution Host + Live Carrier Portals [ESTES, SAIA, Forward Air] <-> 4-Stage Python Async Scraping Engine <-> PLG Backend API Platform [Gateway, OrderEntry APIs, TMS DBs] + Bottom Observability/Diagnostics/Webhook Layer).
- **Figure 2:** Authentication, Secret Hygiene & Anti-Bot Security Architecture (PLG Backend API <-> Carrier Web Scraper Host <-> Public Carrier Portals + Data Boundary & Governance Controls box).
- **Figure 3:** 6-Stage Tracking Lifecycle & Data Boundary (Stage 1 Intake -> Stage 2 Browser Launch -> Stage 3 PRO Entry & XHR Capture -> Stage 4 Pure Python Normalization -> Stage 5 Pydantic TMS Validation -> Stage 6 Activity POST & Audit Log, mapped cleanly to PLG Intake APIs, Local Runtime Files, and PLG TMS Activity Persistence).
```

---

## PART 2 — Copy-Paste Prompt to Generate the 10-Slide Executive Briefing PPT (`.pptx`)

```text
Using the attached CoreData and PACCAR 10-slide Executive Briefing PowerPoint decks as the exact visual style, layout structure, and executive storytelling template, create a polished 10-slide widescreen (16:9) PowerPoint presentation (.pptx) for **Carrier Tracking Web Scraping Automation (ESTES Express Lines, SAIA LTL Freight & Forward Air)** for **Pegasus Logistics Group** (Prepared by: Usha Kiran Alluri, Version 01).

Target Audience: Delivery Manager | Business Stakeholders | Non-Technical Leadership.
Visual Palette: Deep Navy (#0D3B66), Bright Cyan (#0088BB), Emerald (#059669), Purple (#7B1FA2), Amber (#D97706), clean white slides (#FFFFFF) with structured cards, top accent bar, eyebrow labels, and consistent footer ("Carrier Tracking Web Scraping Automation | Executive Briefing" | "Slide X of 10").

Follow this exact 10-slide outline:

- **Slide 1 — Cover Slide (Dark Navy Hero Layout):**
  - Title: Carrier Tracking Web Scraping Automation Platform
  - Subtitle: Project Milestones, Solution Architecture & Business Outcomes — Integrated Freight Carriers: ESTES Express Lines, SAIA LTL Freight & Forward Air
  - Audience Badge: TARGET AUDIENCE: Delivery Manager | Business Stakeholders | Non-Technical Leadership
  - Right Summary Panel: ESTES (ESTE03 / Playwright Stealth / 20 PROs), SAIA (SAI001 / Patchright Chrome / 30 PROs), Forward Air (FORW-LTL / Patchright Chrome / 10 PROs).

- **Slide 2 — Business Challenges (2x2 Grid: CHALLENGE 01–04):**
  - Headline: Manual Multi-Carrier Tracking Slows Visibility and Creates TMS Data Gaps
  - CHALLENGE 01: Manual Portal Lookups (Impact: High Administrative Overhead)
  - CHALLENGE 02: Anti-Bot & Dynamic Portal Barriers — Cloudflare, cookie banners, reCAPTCHA, JS forms (Impact: Brittle & Unreliable Tracking)
  - CHALLENGE 03: Fragmented Data & Timezone Drift — GeoJSON ordering, local offsets, airport codes, PODs (Impact: TMS Data Discrepancies)
  - CHALLENGE 04: Lack of Centralized Visibility — Delayed updates & hidden failed lookups (Impact: Delayed Shipment Traceability)

- **Slide 3 — End-to-End Automated Pipeline (4 Horizontal Stage Cards + Dark Navy Architecture Banner):**
  - Headline: End-to-End Automated Pipeline Replaces Manual Lookups with Live XHR Capture
  - STAGE 01: 1. Backend Intake — Active configs & pending shipments via PLG APIs; PRO dedup & frequency gate.
  - STAGE 02: 2. Stealth Scraping — Playwright Stealth (ESTES) & Patchright Chrome (SAIA, Forward Air) intercept live JSON APIs.
  - STAGE 03: 3. Map & Validate — Pure Python mappers normalize statuses, GeoJSON, offsets & PODs into strict Pydantic contracts.
  - STAGE 04: 4. Publish & Audit — Posts 1 AddCarrierActivity per housebill, logs 13-step timings & alerts ops on anti-bot blocks.
  - Bottom Banner (CORE AUTOMATION SOLUTION ARCHITECTURE): Zero local database; PLG Backend APIs remain the single source of truth while isolated carrier plugins capture live JSON network responses with strict Pydantic validation.

- **Slide 4 — MILESTONE 1: BACKEND INTAKE & THREE-PILLAR ARCHITECTURE (Left Deliverables + Right Business Value):**
  - Headline: Backend-Driven Plugin Architecture Centralizes Control and Eliminates Local State
  - Deliverables: Backend-Owned Configuration (`GetCarrierConfigurationDetails`), Deduplicated Shipment Intake (`GetCarrierShipmentDetails`), Self-Contained Carrier Registry (`ESTE03`, `SAI001`, `FORW-LTL`), Bounded Browser Concurrency (1 browser at a time default, per-carrier locks, 3h daemon).
  - Business Value: Single Source of Truth (live URL/cadence updates with zero redeployment); Plug-and-Play Scalability (onboard future carriers without touching core code).

- **Slide 5 — MILESTONE 2: ESTES EXPRESS LINES (ESTE03) INTEGRATION (Left Deliverables + Right Business Value):**
  - Headline: ESTES Express Integration Automates 20-PRO Batch Tracking with Geo-Precision
  - Deliverables: Playwright Stealth & 20-PRO Batches (10-digit PROs + line verification), Per-PRO Network JSON Interception (`myestes-api`/`cloudapi` + explicit `50010` not-found), GeoJSON `[lng, lat]` swap & Nested Movement History Normalization (preserves offsets, source-only POD), Individual Missing-PRO Fallback Retry.
  - Business Value: High Batch Throughput (20 PROs/submission, zero truncation); High-Fidelity Delivery Data (accurate PODs, city/state & terminal coordinates).

- **Slide 6 — MILESTONE 3: SAIA LTL FREIGHT (SAI001) INTEGRATION (Left Deliverables + Right Business Value):**
  - Headline: SAIA Integration Combines Anti-Bot Resilience with Two-Phase Full-Detail Capture
  - Deliverables: Patchright Chrome & Gradual Human Pacing (30 eleven-digit PROs, 250ms/char typing), Two-Phase Summary (`find-by-pro-number`) + Full Details click (`find-full-details`), Smart reCAPTCHA & Headed Assist Flow (60s human wait or headless `ChallengeError`), Persisted Session State (`chmod 0o600`).
  - Business Value: Complete Milestone & POD Capture (full history, delivery time, pieces, weight, signature); Zero False Not-Found Corruption.

- **Slide 7 — MILESTONE 4: FORWARD AIR (FORW-LTL) & PYDANTIC TMS CONTRACT (Left Deliverables + Right Business Value):**
  - Headline: Forward Air Integration and Strict Pydantic Contracts Guarantee Clean TMS Delivery
  - Deliverables: Patchright Tag-Chip Automation (10 airbills preserving leading zeros, fill + Enter, force submit), Batch Results & Airport Events (`api-prod.forwardair.com/tracking/shipments`, local offsets, PODs, `airportCode`), Strict Pydantic v2 TMS Contract (`extra='forbid'`, 50-char event code cap preventing TMS HTTP 500, 2000-char log caps), Per-Housebill Publishing with 5xx Retries & Body Rejection Checks.
  - Business Value: Zero TMS Schema Rejections; Unified Multi-Carrier Schema across ESTES, SAIA, and Forward Air.

- **Slide 8 — Reliability, Diagnostics & Exception Handling (4 Pillar Cards + Dark Navy Business Value Banner):**
  - Headline: 13-Step Lifecycle Tracing and Fault Isolation Maximize System Reliability
  - 4 Pillars: Per-Carrier & Chunk Isolation (Fault Tolerance), 13-Step Tracing & Failure Artifacts (Deep Diagnostics: PNG, DOM HTML, URL info, `trace.zip`), Anti-Bot Escalation & Headed Assist (Self-Healing Ops: 6h-deduped `ALERT_WEBHOOK_URL` + `assist`), Crash-Safe Logs & Secret Hygiene (Audit Observability: `FlushFileHandler` + automatic token/cookie redaction).
  - Footer Banner: High operational uptime, zero corrupted TMS records, and rapid root-cause triage with `diagnose` (Steps 1–7) & `probe.py`.

- **Slide 9 — Project Milestone Roadmap (6 Horizontal Stage Cards + Roadmap Status Banner):**
  - Headline: Structured Carrier Rollout and Contract Testing Pave the Way for Production
  - 1. Core Engine (COMPLETED 100%)
  - 2. ESTES / ESTE03 (COMPLETED 100%)
  - 3. SAIA / SAI001 (COMPLETED 100%)
  - 4. Forward Air / FORW-LTL (COMPLETED 100%)
  - 5. QA & UAT (IN PROGRESS 90% — 54 pytest tests passing; live dry-run & business UAT active)
  - 6. Production (TARGET DEPLOY READY — scheduled daemon / Task Scheduler cutover & hypercare)
  - Footer Banner: ROADMAP STATUS: All 3 Carriers Built & Contract-Tested (54 Automated Tests) | UAT Active | Production Ready.

- **Slide 10 — Business Impact & Closing Vision Statement (3x2 KPI Cards + Closing Quote Banner):**
  - Headline: Automated Carrier Scraping Transforms Freight Visibility into a Scalable Asset
  - 6 KPI Cards: 3 Carriers Unified (ESTES, SAIA & Forward Air), Zero Manual Lookups (Automated 3-Hour Cadence), High Data Fidelity (Live XHR JSON Interception), 100% TMS Compliance (Strict Pydantic v2 Contracts), Zero Local Database (API-First Governance), Rapid Triage & Scale (13-Step Logs & Plugin Design).
  - Closing Vision Statement: "Automating multi-carrier freight tracking across ESTES, SAIA, and Forward Air—delivering a resilient, API-first, auditable, and scalable visibility platform for Pegasus Logistics Group."
```

---

## PART 3 — Architecture Diagrams (Mermaid Source for Wikis / Markdown / Docs)

### Figure 1 — End-to-End System Architecture

```mermaid
flowchart LR
    subgraph Host["Execution Host (Windows / Linux)"]
        SCHED["Python CLI & Daemon / Task Scheduler\n(run-once | daemon 3h | assist)"]
    end

    subgraph Portals["Live Carrier Tracking Portals"]
        ESTES["ESTES Express (ESTE03)\nPlaywright Stealth • 20 PROs/batch"]
        SAIA["SAIA LTL Freight (SAI001)\nPatchright Chrome • 30 PROs/batch"]
        FWDA["Forward Air (FORW-LTL)\nPatchright Chrome • 10 PROs/batch"]
    end

    subgraph Engine["Carrier Web Scraping Engine (Python 3.13 Async)"]
        S1["1. Intake & Runner Orchestrator\n(Configs, Shipments, Dedup, Semaphore Lock)"]
        S2["2. Carrier Plugins & Browser Engine\n(estes, saia, forward_air • XHR Capture + reCAPTCHA)"]
        S3["3. Pure Python Mappers\n(GeoJSON Swap, Offsets, POD, Status Maps)"]
        S4["4. Pydantic TMS Contract & Publisher\n(CarrierActivityPayload • 50-char Cap • 1 POST/HB)"]
        S1 --> S2 --> S3 --> S4
    end

    subgraph PLG["PLG Backend API Platform (Zero Local DB)"]
        GW["PLG HTTPS REST API Gateway\n(TLS 1.2+ • Bearer Token • 3x Backoff)"]
        API["OrderEntry Tracking APIs\nGET GetCarrierConfigurationDetails\nPOST GetCarrierShipmentDetails\nPOST AddCarrierActivity"]
        DB["PLG Enterprise TMS / Portal DBs\n(Accessed ONLY via Backend APIs)"]
        GW --> API --> DB
    end

    subgraph Obs["Observability, Diagnostics & Alerting (Files & Webhooks Only)"]
        LOG["Structured Run Logging\n(logs/run_*.log • Secret Redaction)"]
        DIAG["13-Step Tracing & Failure Artifacts\n(PNG, HTML, info.txt, trace.zip)"]
        ALERT["Intervention Webhook Alerts\n(ALERT_WEBHOOK_URL • 6h Dedup)"]
        LOG --> DIAG --> ALERT
    end

    SCHED -->|Triggers| S1
    Portals <-->|XHR JSON| S2
    S1 <-->|Intake APIs| GW
    S4 -->|AddCarrierActivity| GW
    Engine -.->|Logs & Artifacts| DIAG
```

### Figure 2 — Authentication, Secret Hygiene & Anti-Bot Security

```mermaid
flowchart LR
    PLG["PLG Backend API & Token Auth\n• HTTPS / TLS 1.2+\n• Bearer TRACKER_API_TOKEN\n• Configurable CARRIER_ACTIVITY_AUTH\n• Backend-Owned URLs & Intake"]
    HOST["Carrier Web Scraper Runtime Host\n• Environment-Only Secrets (.env / Vault)\n• Pydantic SecretStr Wrapping\n• Runtime Log, URL & Proxy Redaction\n• Scoped Browser State (chmod 600)"]
    SITES["Public Carrier Sites\n(ESTES, SAIA, Forward Air)\n• No Global Login Required\n• Playwright Stealth & Patchright\n• OneTrust & Block-Page Guards\n• Human-Assisted reCAPTCHA"]

    HOST -->|Bearer Token & Activity POST| PLG
    PLG -->|Configs & Pending PROs| HOST
    HOST <-->|Stealth HTTPS / XHR JSON| SITES
```

### Figure 3 — 6-Stage Tracking Lifecycle & Data Boundary

```mermaid
flowchart TD
    ST1["Stage 1: Backend Intake & Dedup"] --> ST2["Stage 2: Browser Launch & Navigation"]
    ST2 --> ST3["Stage 3: PRO Entry & XHR Capture"]
    ST3 --> ST4["Stage 4: Pure Python Normalization"]
    ST4 --> ST5["Stage 5: Pydantic TMS Validation"]
    ST5 --> ST6["Stage 6: Activity POST & Audit Log"]

    ST1 --> INTAKE["PLG Intake APIs (Source of Truth)\nGetCarrierConfigurationDetails\nGetCarrierShipmentDetails"]
    ST3 -.-> LOCAL["Local Telemetry & Runtime Files\nlogs/run_*.log • PNG/HTML/trace.zip\nBrowser State (chmod 600) • Zero Local DB"]
    ST6 --> PUB["PLG TMS Activity Persistence (API Only)\nPOST AddCarrierActivity (1 / Housebill)\nmlStatus: 3=Success | 4=Failed/NotFound"]
```

---

## PART 4 — Quick CLI & Verification Command Reference

```powershell
# Run one full cycle across all active carriers
python -m app.main run-once --force

# Run per carrier (ESTES, SAIA, Forward Air)
python -m app.main run-once --force --carrier ESTE03
python -m app.main run-once --force --carrier SAI001
python -m app.main run-once --force --carrier FORW-LTL

# Safe dry run (scrape + validate Pydantic TMS payloads without posting)
python -m app.main run-once --force --dry-run

# Run recurring daemon (default RUN_INTERVAL_HOURS=3)
python -m app.main daemon

# Headed browser session for manual anti-bot / reCAPTCHA refresh
python -m app.main assist SAI001 --client <billTo>

# Browser lifecycle diagnostic (Steps 1-7, no PRO entry or TMS POST)
python -m app.tools.diagnose --carrier ESTE03 --headed
python -m app.tools.diagnose --carrier SAI001 --headed
python -m app.tools.diagnose --carrier FORW-LTL --headed

# Live single-PRO probe
python scripts/probe.py <client> estes <PRO> --headed

# Run automated pytest suite (core + all 3 carriers)
pytest tests/core tests/carriers/estes tests/carriers/saia tests/carriers/forward_air tests/carriers/test_carrier_contracts.py
```
