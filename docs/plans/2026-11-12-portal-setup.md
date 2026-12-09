# Portal-Only Library Hub Setup Plan

> For Hermes: use subagent-driven-development with tests-first and review gates.

Goal: Let the owner set the dashboard password and configure library accounts entirely through the private HTTPS portal without terminal setup.

Architecture: Add a CSRF-protected one-time first-admin form available only while no admin exists. After authentication, add a settings page with per-library credential forms; persist card/PIN only through existing encrypted credential storage and never echo, log, export, or expose them. Keep the existing read-only connector and sync flow; account changes clear that library's old snapshot as the current CLI does.

Tech Stack: Existing FastAPI/Jinja2/SQLite/httpx app; no new dependencies.

Constraints: Only exact configured HTTPS origins; existing TrustedHost, CSRF, secure-cookie, request-size and rate-limit protections remain. No credential management API without authenticated session; no account mutations beyond storing credentials locally. No secrets in chat, URLs, logs, fixtures, page responses, or notifications. Credentials submitted only through TLS (prefer Tailscale URL; LAN endpoint has self-signed cert).

## Task 1: Safe first-admin web setup

Files: `hub/app.py`, `hub/store.py`, `hub/templates/setup.html`, `tests/test_hub.py`, `tests/test_security_cli.py`.

- Test setup page creates an anonymous CSRF session, validates matching password confirmation and minimum 14 characters, checks trusted Origin, and initializes the first admin only.
- Make initial-admin creation atomic so concurrent requests cannot overwrite/reset an existing admin.
- On success, rotate to an authenticated session and redirect to dashboard or account settings. On failure, fixed safe message; never reflect password.
- Existing admin means `/setup` redirects to sign-in. No public password reset endpoint.

## Task 2: Authenticated portal account settings

Files: `hub/app.py`, create `hub/templates/settings.html`, modify dashboard navigation/template and styles, tests.

- Authenticated GET settings page shows only connected/not-connected state and sync health; never show stored card/PIN or decrypt for display.
- Per-library POST form requires HTTPS trusted Origin, CSRF, exact provider ID, bounded non-empty card/PIN inputs. Persist with `Store.set_credentials()` (existing encryption and snapshot-clearing semantics). Do not return submitted data; use PRG redirect and fixed status text.
- Include explicit duplicate-submit/rate limiting and ensure errors do not interpolate secrets.
- Expose a portal action to request the existing rate-limited read-only refresh after configuration; no renew/cancel actions.

## Verification

- Write tests first and confirm failure, then implement.
- Run focused app/security tests, full `.venv/bin/python -m pytest -q`, and `TMPDIR=/home/victorbuenog/.hermes/cache/scratch .venv/bin/python tests/smoke.py`.
- Extend isolated HTTPS smoke to create the first admin in browser and configure synthetic credentials through portal, verify values are encrypted and absent from rendered pages/responses/logs/export, then verify login and sync-failure behavior without live catalog network.
- Independent spec review, then independent quality/security review.
- Only after both reviews pass, restart the already-deployed user service and verify LAN and Tailscale HTTPS setup/login/account page rendering and unauthenticated API denial. Do not reset/recreate data; retain the current runtime DB/key and snapshots. Preserve additive nginx/Tailscale config and existing Funnel state.
