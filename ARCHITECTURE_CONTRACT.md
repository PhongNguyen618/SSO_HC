# Architecture Contract

<!-- SSO-PLATFORM-ADMIN-REVIEWED -->

## Project boundary

- Application: `sso-hc`.
- Data ownership: `sso-hc` owns its local SQLite database (`SSO_HC.db`, tables `athletes`, `activities`, `competition_events`, `competition_registrations`, `mets_rules`, `reward_rules`, `badge_rules`, `event_multipliers`, `support_tickets`, `configs`, `archived_events`, `hidden_reward_configs`) and uploaded media under `static/uploads/`.
- External integrations: Strava OAuth2 & Webhook API (credentials supplied via environment variables or admin config in DB; never committed).
- Public ingress: `ssohc.ppt-sso.com` is routed via SSO Platform Gateway to local upstream `http://127.0.0.1:8082` (container port `8000`; local direct dev port `8008`).
- Cross-project integration must use versioned APIs/capabilities declared in SSO Platform.
- Do not import private code from other repositories or connect directly to another project's database.
- Secrets are supplied by environment/secret manager references and are never committed.
- Missing required dependencies (e.g. database connectivity on `/readyz`) fail closed with HTTP `503`; no synthetic success.
