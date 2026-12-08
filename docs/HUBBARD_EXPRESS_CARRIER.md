# Hubbard Express Air Freight (`HUBB`, Carrier ID `577`)

This document describes the portal investigation findings, e-Courier API contract, architecture, configuration, and testing for the **Hubbard Express Air Freight** carrier integration.

---

## 1. Portal Investigation Findings

- **Entry URL**: `https://hubbardexpress.e-courier.com/hubbardexpress/portal`
- **Redirected Portal URL**: `https://portal.e-courier.com/login?tenantId=RJe5ZE7vGxtpGSsil1Z58`
- **Guest Tracking Route**: `https://portal.e-courier.com/guest-tracking?tenantId=RJe5ZE7vGxtpGSsil1Z58`
- **Frontend Stack**: React SPA (Webpack), BlueprintJS v5, Apollo Client (REST link to legacy `.asmx` JSON endpoints), ConfigCat React SDK, Google Maps JS API, Google reCAPTCHA.

### Discovered e-Courier API Endpoints
- **Base URL**: `https://hubbardexpress.e-courier.com/hubbardexpress/software/xml/ecJsonCustomerPortal.asmx`
- **Guest Tracking (`POST .../GuestSearchOrders`)**:
  - Headers: `Accept: application/json`, `Content-Type: application/json` (no auth/tenant headers)
  - Request Body:
    ```json
    {"OrderNumber": "12000763", "ZipCode": "75201", "Page": 1, "PageSize": 10, "FilterAuth": false}
    ```
  - Response Structure: `{ "Status", "StatusDescription", "Total", "Results": [ { "OrderID", "OrderNumber", "OrderAuth", "OrderStatus", "Stops", "OrderEvents", ... } ] }`
- **Branding/Session (`POST .../GetBrandingInfo`)**:
  - Uses `customerid` and `userguid` headers (empty in guest mode, populated in authenticated mode).
- **Authenticated Flow (`POST .../SearchOrders` & `POST .../GetJsonOrder`) — Verified Live**:
  - **No Destination ZIP required** when authenticated (`userguid` + `customerid` headers).
  - `POST .../SearchOrders`:
    ```json
    {"Keyword": "12000763", "FromDate": "06/07/2026", "ToDate": "12/04/2026", "Page": 1, "PageSize": 10, "ShowCompleted": true, "IsOrderNumber": false, "StatusFilter": ""}
    ```
    Returns `{"Total": "3", "Orders": [...]}` — searches across both `OrderNumber` and Pegasus HAWB (`OrderAuth`). When multiple legs share a HAWB (e.g., `12000763` -> Orders `540537`, `541095`, `540535`), the mapper selects the latest/final delivery leg (`540537`).
  - `POST .../GetJsonOrder`:
    ```json
    {"OrderID": "540537"}
    ```
    Returns `{"Order": {"@OrderID": "540537", "@Auth": "12000763", "@PodName": "Alyssa Verrell", "@PodDateTime": "11/13/2026 11:09:23 AM", "Stops": {"Stop": [...]}, "Jobs": {"Job": {"JobStops": {"JobStop": [...]}}}, "OrderFiles": {"OrderFile": {...}}}}`.

### Validation, ZIP, & Anti-Bot Requirements
1. **Destination ZIP Code is mandatory in guest mode**: Submitting an order number with a blank Destination ZIP highlights the ZIP input in red and sends zero network requests (unless `DestZipRequired === false` in direct-link mode).
2. **Cloudflare Turnstile**: Both `hubbardexpress.e-courier.com` and `portal.e-courier.com` enforce Cloudflare managed challenges (`HTTP 403`, `cf-mitigated: challenge`) for non-browser HTTP clients and fresh headless browsers. The integration detects Cloudflare challenges and escalates `HubbardChallengeError` (`ChallengeError`) to `InterventionQueue` without attempting to bypass them.
3. **Google reCAPTCHA Throttling**: After 3 guest searches in the UI, the portal displays a reCAPTCHA modal (`data-testid="captcha-modal"`), which is also detected and escalated as `HubbardChallengeError`.

---

## 2. Architecture & File Layout

```text
app/carriers/hubbard_express/
├── __init__.py      # Public package exports
├── config.py        # HubbardExpressConfig(CarrierDefinition) & HUBBARD_EXPRESS_CONFIG
├── exceptions.py    # Typed validation, ZIP, auth, challenge, timeout, and network errors
├── auth.py          # Credential, session token, and destination ZIP resolution + secret redaction
├── client.py        # Async httpx client for e-Courier ecJsonCustomerPortal.asmx endpoints
├── mapper.py        # Pure Python e-Courier JSON -> TrackingResult -> CarrierActivityPayload
└── scraper.py       # HubbardExpressCarrier(BaseCarrier) plugin registered in BUILTIN_CARRIERS
```

Registered in `app/carriers/registry.py` under code `HUBB` with aliases `HUBBARD`, `HUBBARD_EXPRESS`, and `577`.

---

## 3. Configuration

### Guest Tracking Destination ZIP Configuration
Configure destination ZIP codes via environment variables (or `.env`):
```dotenv
# Per-order ZIP (highest env precedence)
HUBB_ZIP_12000763=75201

# JSON map of order_number -> zip_code
HUBB_DEST_ZIP_MAP={"12000763":"75201"}

# Optional default destination ZIP
HUBB_DEFAULT_DEST_ZIP=75201
```

### Account Credentials (Optional Authenticated Mode)
Credentials are resolved in strict precedence order:
1. PLG backend `CarrierConfig.user_name` / `CarrierConfig.password`
2. Environment variables `HUBB_USERNAME` / `HUBB_PASSWORD` (or `HUBBARD_EXPRESS_USERNAME` / `HUBBARD_EXPRESS_PASSWORD`)
3. Read-only `.env` fallback

Passwords and `user_guid` session tokens are automatically registered with `app.logging_setup.register_secret()` and redacted from logs and `repr()`.

### Seeding Browser Clearance (`assist` Mode)
If Cloudflare challenges headless sessions, seed/refresh persisted browser `storage_state`:
```powershell
python -m app.main assist HUBB
```

---

## 4. Running & Testing

```powershell
# Run Hubbard Express + contract tests
.\.venv\Scripts\pytest -v tests/carriers/hubbard_express/ tests/carriers/test_carrier_contracts.py

# Run full regression suite
.\.venv\Scripts\pytest -v

# Dry-run via application CLI
python -m app.main run-once --force --dry-run --carrier HUBB
```
