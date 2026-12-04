# TryPallet Carrier Integrations (`SPEC-MCO`, `BATO-BTR`, `AIRP-LMT`, `AIRP-EUF`, `EAST-BDL`)

This document describes the architecture, authentication/session management, `.env`-driven carrier enablement, GraphQL extraction, field mapping, carrier-specific behavior, and testing workflow for the 4 TryPallet-hosted cartage carriers (5 PLG carrier codes) integrated into the scraping application.

---

## 1. Architecture & File Layout

All TryPallet portal concerns live cleanly inside `app/carriers/` without altering `app/core/`, `app/backend/`, `app/tms/payload.py`, `app/browser/`, or any existing carriers (`estes`, `saia`, `forward_air`):

```text
app/carriers/
├── trypallet/              # Shared TryPallet platform base (auth, GraphQL, pagination, mapping)
│   ├── __init__.py
│   ├── config.py           # TryPalletCarrierDefinition(CarrierDefinition)
│   ├── graphql.py          # Verified inline GraphQL queries + UNAUTHENTICATED/error helpers
│   ├── auth.py             # 4-tier credential resolution, secret redaction, login & session probe
│   ├── env_config.py       # .env / env-var driven carrier enablement & dynamic CODE=TARGET mapping
│   ├── base.py             # BaseTryPalletCarrier(BaseCarrier): session reuse, pagination, scrape_chunk
│   └── mapper.py           # Shared status maps, reference ranking, summary, TrackingResult, TMS payload
├── spec/                   # Special Service Freight Co. of the Carolinas (SPEC-MCO)
├── airp/                   # Airport Drayage (AIRP-LMT, AIRP-EUF)
├── east/                   # East Coast Logistics (EAST-BDL)
├── bato/                   # Baton Rouge Cargo (BATO-BTR)
└── registry.py             # BUILTIN_CARRIERS registration (loads TryPallet carriers via env_config)
```

Every carrier package (`spec/`, `airp/`, `east/`, `bato/`) contains `config.py`, `scraper.py`, `mapper.py`, and `__init__.py`, strictly honoring the plugin contract enforced by `tests/carriers/test_carrier_contracts.py` (uppercase `code`, unique aliases, valid browser engine, and **no** static `tracking_url`, `bill_to`, or `password` attributes).

---

## 2. Authentication, Session Persistence & Expiry Handling

TryPallet (`https://app.trypallet.com/`) uses cookie-based authentication (`appSession` cookie on `.trypallet.com`, no Bearer token and no `localStorage` tokens).

### 2.1 Four-Tier Credential Resolution (`app/carriers/trypallet/auth.py`)
Credentials are never hardcoded in source files or `CarrierDefinition`. At runtime, `resolve_credentials(runtime_config, carrier_code)` resolves credentials in strict precedence order:
1. Backend `CarrierConfig.user_name` / `CarrierConfig.password` (from `GetCarrierConfigurationDetails`)
2. Per-carrier environment variables: `TRYPALLET_<CODE>_USERNAME` / `TRYPALLET_<CODE>_PASSWORD` (e.g. `TRYPALLET_SPEC_USERNAME`)
3. Shared TryPallet environment variables: `TRYPALLET_USERNAME` / `TRYPALLET_PASSWORD`
4. Read-only fallback parsing of workspace `.env` (strips comments/quotes without mutating `os.environ`)

Every resolved password is immediately registered with `app.logging_setup.register_secret()` so it is redacted from all logs, URLs, and error messages.

### 2.2 Session Reuse, Expiry Detection & Re-Authentication
- **Persistence**: `TryPalletCarrierDefinition` sets `BrowserConfig(engine="playwright_stealth", headless=True, persist_state=True)`. `PlaywrightProvider` loads and persists `storage_state` under `BROWSER_STATE_DIR` (default `app/runtime/browser/<client>_<code>.json`).
- **Pre-scrape Probe (`_open_tracking_page`)**: Navigates to the portal URL, checks for anti-bot blocks (`looks_blocked`) and login redirects (`#email` / `#password` via `is_login_page`), and probes `MeAsThirdPartyUser` against `https://api.trypallet.com/graphql`. If valid, the cached session is reused with zero re-login.
- **HTTP 200 `UNAUTHENTICATED` Handling**: TryPallet signals expired GraphQL sessions with **HTTP 200** and `errors[0].extensions.code == "UNAUTHENTICATED"` (never HTTP 401). `BaseTryPalletCarrier.graphql_request()` detects both HTTP 401/403 and GraphQL `UNAUTHENTICATED`, acquires the shared per-loop portal login lock (`get_portal_login_lock()`), re-authenticates once, saves refreshed cookies (`await session.save_state()`), and retries the query once.
- **Fail-Safe Escalation (`ChallengeError`)**: Missing credentials, invalid credentials, CAPTCHA/MFA prompts, or persistent `UNAUTHENTICATED` after re-auth raise `ChallengeError`. `Runner` routes `ChallengeError` to `InterventionQueue` and marks affected shipments `outcome="error"` (never misreporting them as `not_found`).

---

## 3. Target Carriers, `.env` Activation & Carrier-Specific Differences

All 4 TryPallet companies (5 PLG carrier codes) share the same TryPallet portal login and GraphQL schema, scoped cleanly by `company_uuid` (`companyFilter`) rather than raw display name or single `contact_uuid`.

| PLG Code | Canonical Name | Exact TryPallet `company.name` | Company UUID | SCAC | Aliases | HAWB & Data Quirks |
|---|---|---|---|---|---|---|
| `SPEC-MCO` | Special Service Freight Co. of the Carolinas | `'SPECIAL SERVICE FREIGHT CO. OF THE CAROLINAS, INC'` | `6ddf831b-bae2-48b3-b278-211f5fd17a18` | `SSFH` | `SPEC`, `SSFH`, `SPECIAL_SERVICE`, `SPEC_FREIGHT` | Mix of plain numeric (`139107381`) and spaced station-prefixed (`DFW 139107426`) HAWBs; 2 contacts under account; orders include `LINE_HAUL` (empty `legs`) & `ORDER_CHARGES` alongside `REGULAR`. |
| `AIRP-LMT` | Airport Drayage (LMT) | `'Airport Drayage'` | `62467149-6c94-422f-9a14-f92540081b21` | `ATJD` | `AIRP`, `ATJD`, `AIRPORT_DRAYAGE` | Spaced station-prefixed HAWBs (`DFW 23707228`) and letter-suffixed variants (`DFW 139112200A` alongside `DFW 139112200`); `leg.status` often remains `"CREATED"` when `endStop.status == "COMPLETED"`; `LINE_HAUL` / `ORDER_CHARGES` present. |
| `AIRP-EUF` | Airport Drayage (EUF) | `'Airport Drayage'` | `62467149-6c94-422f-9a14-f92540081b21` | `ATJD` | *(none — distinct PLG code)* | Same TryPallet company (`Airport Drayage`) and HAWB/stop behavior as `AIRP-LMT`, registered as its own `AirpEufCarrier` class so schedule gating and `--carrier AIRP-EUF` stay independent. |
| `EAST-BDL` | East Coast Logistics | `'East Coast Logistics'` | `c0c95c2a-42f2-4374-a3f4-1f4435d21a6e` | `ECGC` | `EAST`, `ECGC`, `EAST_COAST`, `EAST_COAST_LOGISTICS` | Clean numeric HAWBs (`23707161`, `23705774`, `439922`); `REGULAR` shipments only; `TRANSFER` stops frequently carry blank addresses (`""`) that are ignored; pickup shipments mirror the shipper address in `consigneeAddress` (never treated as destination). |
| `BATO-BTR` | Baton Rouge Cargo | `'Baton Rouge Cargo '` *(trailing space)* | `25727df7-6997-4623-809f-345fb50e337b` | `BRBF` | `BATO`, `BRBF`, `BATON_ROUGE`, `BATON_ROUGE_CARGO` | Raw company name has a trailing space (stripped in output; filtered by `company_uuid`); unspaced station-prefixed HAWBs (`DFW23706511`) alongside numeric HAWBs; 2 contacts (`PEGASUS` + `ETrac`); `leg.status == "CREATED"` quirk; `LINE_HAUL` / `ORDER_CHARGES` present. |

### 3.1 Enabling, Disabling, or Adding TryPallet Carriers via `.env` (No Code Changes)
`app/carriers/trypallet/env_config.py` reads environment variables first, then workspace `.env`:
```dotenv
# Enable specific TryPallet carriers (leave unset/ALL for all 5; set NONE to disable all TryPallet carriers):
TRYPALLET_ENABLED_CARRIERS=SPEC-MCO,BATO-BTR,AIRP-LMT,AIRP-EUF,EAST-BDL

# Optional: Dynamically map/add new TryPallet codes without changing Python code:
# TRYPALLET_CARRIERS=SPEC-CLT=SPEC,VICT-DFW=Victory Final Mile
```
- Disabling or subsetting via `TRYPALLET_ENABLED_CARRIERS` never affects non-TryPallet carriers (`ESTES`, `FORWARDAIR`, `SAIA`).
- New suffixed codes whose prefix matches a built-in TryPallet carrier (e.g. `SPEC-CLT`, `AIRP-LAX`) can be listed directly in `TRYPALLET_ENABLED_CARRIERS`, or any TryPallet company on the account can be bound via `TRYPALLET_CARRIERS=CODE=<company_uuid|SCAC|company_name>`.

---

## 4. GraphQL Extraction, Pagination & Reference Matching

### 4.1 Queries (`app/carriers/trypallet/graphql.py`)
All queries are sent inline to `POST https://api.trypallet.com/graphql` using the browser session's `appSession` cookie (`session.context.request.post` with `page.evaluate` fallback):
- **`MeAsThirdPartyUser`**: Confirms authentication and resolves/validates `company_uuid` (fallback chain: UUID -> SCAC/alt-SCAC -> stripped company name -> prefix).
- **`CustomerPortalOrders`**: Relay cursor pagination (`first`, `after`, `companyFilter`, `searchText`, optional `orderStatusBuckets`/date filters) with `pageInfo { startCursor endCursor hasNextPage hasPreviousPage }`. `fetch_orders_paginated()` walks pages up to `max_pages` and deduplicates by `node.uuid`.
- **`OrderDetail`**: Fetches `order(uuid: $uuid) { ... on StandardOrderEntity { ... } }` including identifiers, status/flags, timestamps, `shipments[].legs[].endStop`, `packages[].pieces[]`, and **nested `orderEvents`** (critical: root `orderEvents(orderUuid: ...)` returns `[]` for `ThirdPartyUser`, whereas nested `order.orderEvents` returns the full event history).
- **`EtaForCustomerPortal` & `DocumentsByShipment`**: Optional per-shipment enrichment wrapped safely in `fetch_order_extras()` so sub-query errors never fail an order. Presigned URLs (`preSignedGetUrl`) and `isDeleted == True` documents are excluded.

### 4.2 Reference Normalization & Ranking (`app/carriers/trypallet/mapper.py`)
Because TryPallet's `searchText` performs substring matching (e.g. searching `"139112200"` on `AIRP` returns both `"DFW 139112200A"` and `"DFW 139112200"`), `select_matching_order()` never blindly selects `edges[0]`:
- `normalize_reference()` uppercases, collapses whitespace, and (when `strip_station_prefix=True`) strips leading 3-letter station prefixes whether spaced (`"DFW 23707228"` -> `"23707228"`), hyphenated (`"ORD-12345678"` -> `"12345678"`), or unspaced (`"DFW23706511"` -> `"23706511"`), while always preserving trailing letters (`"DFW 139112200A"` -> `"139112200A"`).
- Matches are ranked in strict priority order:
  1. Exact case-insensitive HAWB match
  2. Normalized (station-prefix-stripped) exact HAWB match
  3. Exact case-insensitive MAWB or order `name` match
  4. Normalized exact MAWB or order `name` match
  5. Exact case-insensitive PO or reference number (`refNumbers`, `secondaryRefNumber`, `tertiaryRefNumber`) match
  6. Normalized exact PO or reference number match
- A letter-suffixed HAWB (`139112200A`) never matches an unsuffixed query (`139112200`).

---

## 5. Field Mapping & 16-Key TMS Payload Contract

### 5.1 Order & Detailed Status Normalization
| TryPallet Enum | Values | Canonical `TrackingResult.status` | `delivered` |
|---|---|---|---|
| `OrderStatus` (8) | `CREATED` | `BOOKED` | `False` |
| `OrderStatus` | `IN_PROGRESS` | `IN_TRANSIT` | `False` |
| `OrderStatus` | `DELIVERED`, `FINALIZED`, `INVOICED` | `DELIVERED` | `True` |
| `OrderStatus` | `ON_HOLD`, `HAS_ISSUE`, `CANCELLED` | `EXCEPTION` | `False` |
| `OrderDetailedStatus` (36) | `CREATING`, `CREATED`, `PLANNED`, `PARTIALLY_PLANNED`, `PICKUP_SCHEDULED`, `RECOVERY_SCHEDULED`, `TRANSFER_SCHEDULED` | `BOOKED` | `False` |
| `OrderDetailedStatus` | `PICKED`, `PARTIALLY_PICKED`, `RECEIVED`, `RECEIVED_AT_ORIGIN` | `PICKED_UP` | `False` |
| `OrderDetailedStatus` | `DELIVERY_SCHEDULED`, `OUT_FOR_PICKUP`, `OUT_FOR_RECOVERY`, `OUT_FOR_TRANSFER`, `ON_HAND`, `PARTIALLY_ON_HAND`, `LOADED`, `PARTIALLY_LOADED`, `IN_PROGRESS`, `IN_TRANSIT`, `PARTIALLY_IN_TRANSIT`, `ARRIVED`, `PARTIALLY_DELIVERED` | `IN_TRANSIT` | `False` |
| `OrderDetailedStatus` | `OUT_FOR_DELIVERY`, `PARTIALLY_OUT_FOR_DELIVERY` | `OUT_FOR_DELIVERY` | `False` |
| `OrderDetailedStatus` | `DELIVERED`, `COMPLETE`, `CHARGES_FINALIZED`, `ON_INVOICE`, `INVOICE_POSTED` | `DELIVERED` | `True` |
| `OrderDetailedStatus` | `ATTEMPTED`, `ON_HOLD`, `OSD`, `BILLING_ISSUES`, `CANCELLED` | `EXCEPTION` | `False` |

`delivered` is also set `True` if a `REGULAR` `DELIVERY` stop has `status == "COMPLETED"` (unless the order is `CANCELLED`).

### 5.2 Key Field & TMS Wire Mapping Rules
- **Shipment/Stop Filtering**: Only `REGULAR` shipments with non-empty `legs` are used for origin, destination, stop milestones, and POD extraction (`LINE_HAUL` and `ORDER_CHARGES` are ignored).
- **Truthful Nulls (No Fabrication)**:
  - `driver` and `equipment` stay `None` when absent or when `route.driver.displayName` is `None`.
  - `standardShipmentFields.deliveryDate` (which TryPallet populates with *planned* dates on `CREATED` orders) maps to `eta`, never to actual `delivery_date` or `pod_datetime`.
  - `build_trypallet_activity()` sets `pod_datetime_source_only=True` and `include_city_state=True`, ensuring `podDateTime` is strictly `None` on undelivered, missing-POD, or `not_found` payloads (never fabricated from `ml_end`).
- **Events**: Combines filtered nested `orderEvents` (dropping `ORDER_SNAPSHOT`, `*_NOTIFICATION*`, and blank `ORDER_UPDATED`), order milestones (`createdAt`, deduplicated `dateMarkedOnHand`/`receivedDate`, `pickedDate`, `dateMarkedLoaded`, `refusedDate`, `cancelled`), shipment milestones (`dateMarkedOfd`, `dateMarkedFinalized`), and stop milestones (`arrivedAt`, `completedAt`/`driverCompletedAt`). All events are chronologically sorted, deduplicated, formatted as UTC `YYYY-MM-DDTHH:MM:SSZ`, omit `timezone` from the payload, and are capped at `len(code) <= 50` (per Pegasus TMS constraint).
- **16-Key Wire Payload (`CarrierActivityPayload.to_wire_dict()`)**: `housebill`, `proNumber`, `carrierCode` (always backend `job.carrier.carrier_code`), `serviceLevel`, `billTo` (int), `mlStatus` (`3` ok / `4` not_found or error), `mlLog`, `mlStartDateTime`, `mlEndDateTime`, `mlProcessTime`, `mlError`, `reference`, `pieces`, `podName`, `podDateTime`, `events`. Full extracted TryPallet fields (`shipment_id`, `order_name`, `hawb`, `mawb`, `po_number`, `reference_numbers`, `customer`, `carrier`, `created_at`, `updated_at`, `driver`, `equipment`, `documents`, addresses) are preserved in `TrackingResult.raw`.

---

## 6. Usage, Diagnostics & Testing Commands

### Running Scrapes
```powershell
# Dry run for each TryPallet carrier (no TMS POSTs)
python -m app.main run-once --force --dry-run --carrier SPEC-MCO
python -m app.main run-once --force --dry-run --carrier AIRP-LMT
python -m app.main run-once --force --dry-run --carrier AIRP-EUF
python -m app.main run-once --force --dry-run --carrier EAST-BDL
python -m app.main run-once --force --dry-run --carrier BATO-BTR

# Live single-carrier run
python -m app.main run-once --force --carrier EAST-BDL

# Headed browser session to manually seed/refresh TryPallet storage_state
python -m app.main assist EAST-BDL --client <billTo_or_client>
```

### Probing, Direct Terminal Lookup & Diagnostics
```powershell
# Standalone terminal lookup that prints JSON and saves to app/runtime/output/
.\.venv\Scripts\python.exe scripts/trypallet_lookup.py 85615606
.\.venv\Scripts\python.exe scripts/trypallet_lookup.py 85615606 --carrier EAST-BDL --output app/runtime/output/85615606.json
.\.venv\Scripts\python.exe scripts/trypallet_lookup.py 85615606 --carrier EAST-BDL --payload-only

# Single-PRO live probe via PLG backend config (prints raw bundle, normalized TrackingResult, and 16-key TMS payload)
python scripts/probe.py <client> EAST-BDL 23705774 --headed
python scripts/probe.py <client> BATO-BTR 2228553 --headed

# Browser lifecycle diagnostic (steps 1-7)
python -m app.tools.diagnose --carrier EAST-BDL --headed
```

### Automated Tests
```powershell
# Full regression suite (core + existing carriers + TryPallet shared + all 4 carriers)
.\.venv\Scripts\pytest -v

# TryPallet shared + 4-carrier unit tests & automatic contract verification
.\.venv\Scripts\pytest -v tests/carriers/test_carrier_contracts.py tests/carriers/trypallet/ tests/carriers/spec/ tests/carriers/airp/ tests/carriers/east/ tests/carriers/bato/
```
