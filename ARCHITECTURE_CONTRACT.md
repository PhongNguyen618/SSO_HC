# Architecture Contract

<!-- SSO-PLATFORM-ADMIN-REVIEWED -->

## Project boundary

- Application: `sso-hc`.
- This bootstrap does not infer business/data ownership. Confirm ownership here before declaring Integration Ready.
- Cross-project integration must use versioned APIs/capabilities declared in SSO Platform.
- Do not import private code from other repositories or connect directly to another project's database.
- Secrets are supplied by environment/secret manager references and are never committed.
- Missing required dependencies fail closed; no synthetic success.
