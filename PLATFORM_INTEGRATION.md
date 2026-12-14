# Platform Integration

- App ID: `sso-hc`
- Public host: `ssohc.ppt-sso.com`
- Upstream: `http://127.0.0.1:8082` (Docker host port `8082` -> container `8000`; local `run.bat` -> `8008`)

## AI rules

- Resolve cross-project dependencies through the SSO Platform capability catalog.
- Do not infer API paths or token values from another repository.
- Confirm every `provides`/`consumes` entry before activation.

## Platform endpoints implemented

- `GET /healthz`: liveness probe (`{"status": "ok", "service": "sso-hc"}`).
- `GET /readyz`: fail-closed readiness probe checking database connectivity (`SELECT 1`); returns `503` when unavailable.
- `GET /api/platform/v1/dependencies`: dependency status summary including required `database` check.

## Provides

- Platform health/readiness/dependency endpoints (`/healthz`, `/readyz`, `/api/platform/v1/dependencies`).
- Standalone sport club web app & Strava OAuth/webhook integration (no versioned cross-repo service capability exported).

## Consumes

- none (standalone application behind SSO Platform ingress; integrates directly with external Strava API).
