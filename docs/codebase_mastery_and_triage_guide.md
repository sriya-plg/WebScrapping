# Codebase Guide and Troubleshooting

## Runtime Map

- `app/main.py`: CLI (`run-once`, `daemon`, `assist`).
- `app/settings.py`: Environment-only operational settings.
- `app/backend/client.py`: All PLG HTTP calls, retries, and response validation.
- `app/tms/payload.py`: Pydantic `CarrierActivityPayload` and `CarrierActivityEvent` contract.
- `app/carriers/base.py` & `app/carriers/registry.py`: Base carrier lifecycle template and unified carrier registry.
- `app/carriers/shared/`: Opt-in reusable browser actions, reCAPTCHA assist, and parsing helpers.
- `app/carriers/{estes,saia,forward_air}/`: Self-contained carrier configs, scrapers, and mappers.
- `app/browser/`: Playwright (+stealth) and Patchright provider + session state persistence.
- `app/core/`: Carrier-agnostic `intake.py`, `runner.py`, `publisher.py`, `diagnostics.py`, `intervention.py`, `scrape_log.py`.

## Troubleshooting

| Symptom | Likely Cause | Next Step |
|---|---|---|
| Unsupported carrier | Backend `carrierCode` not registered in `app/carriers/registry.py` | Add alias to carrier's `config.py` or implement a new `app/carriers/<carrier>/` package. |
| Tracking URL missing | Backend configuration omitted `trackingUrl` | Update the carrier record in PLG backend. |
| Shipment marked missing | Carrier site DOM or tracking JSON URL changed | Run `python -m app.tools.diagnose --carrier <code> --headed` or `python scripts/probe.py <client> <carrier> --listen` and update `app/carriers/<carrier>/`. |
| CAPTCHA / Cloudflare challenge | Carrier presented anti-bot verification | Run headed (`python -m app.main assist <code> --client <billTo>`). Challenges are reported as errors, never `not_found`. |
| Wrong field or event mapping | Carrier JSON schema changed | Update `app/carriers/<carrier>/mapper.py` and add a fixture test under `tests/carriers/<carrier>/`. |
| HTTP 401/403 from backend | Missing or invalid bearer token | Check `TRACKER_API_TOKEN` and `CARRIER_ACTIVITY_AUTH`. |
