# Scraping Architecture

## Source of Truth

The PLG backend API owns runtime carrier settings (`trackingUrl`, `carrierCode`, `billTo`, `isActive`, `processingFrequency`, `processingDelay`) and shipment intake (`housebill`, `proNumber`). The scraper maintains no local database and relies on the backend for duplicate/change detection.

## Three-Pillar Design

```text
PLG Backend API (app/backend/client.py)
  ├── GET  GetCarrierConfigurationDetails -> CarrierConfig
  ├── POST GetCarrierShipmentDetails      -> ShipmentRef
  └── POST AddCarrierActivity             <- CarrierActivityPayload (Pydantic)
           ▲
           │  app/core/ (intake.py, runner.py, publisher.py)
           ▼
Carrier Plugin (app/carriers/<carrier>/)
  ├── config.py   (typed Pydantic settings: code, aliases, browser, selectors, pacing)
  ├── scraper.py  (Playwright/Patchright interaction & JSON network response capture)
  └── mapper.py   (pure Python raw JSON -> TrackingResult -> CarrierActivityPayload)
```

## Key Invariants

1. **Carrier isolation:** All selectors, response parsing, PRO formatting, and carrier-specific timestamp/event rules live exclusively in `app/carriers/<carrier>/`.
2. **Pydantic TMS contract:** `app/tms/payload.py` enforces `billTo`, `housebill`, `proNumber`, `carrierCode`, `mlStatus` (`3`/`4`), 50-character event `code` capping, 2000-character log/error limits, and numeric coordinate defaults.
3. **Browser concurrency:** Runs one browser at a time by default (`MAX_CONCURRENT_CARRIERS=1`), auto-forced to `1` in headed mode, with per-carrier locks when running headless concurrently.
4. **No global login layer:** All current carriers track publicly. If a future carrier requires portal authentication, it belongs strictly inside that carrier's package.
5. **Network JSON capture:** Playwright (`playwright_stealth`) and Patchright intercept real XHR/Fetch JSON responses rather than scraping rendered HTML.
