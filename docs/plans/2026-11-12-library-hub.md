# Private Library Hub Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** A private physical-loans-and-holds dashboard on pinas for Palo Alto, SJPL, and Sunnyvale, with honest per-library sync state and read-only connectors.

**Architecture:** Python app on loopback only, SQLite data and protected local credential encryption key. Tailscale Serve on dedicated HTTPS port 9443 (never Funnel) and an explicit Wi-Fi LAN HTTPS listener, not the wired/campus network. Library credentials and dashboard password are entered by user through an interactive local CLI (never through assistant/chat). All three catalogs need live authenticated verification before marking working.

**Tech Stack:** Python 3.13, isolated venv, FastAPI/uvicorn, Jinja2, httpx, BeautifulSoup, cryptography, SQLite, pytest; nginx LAN TLS proxy and systemd user service.

## Task 1: App and persistence
Files: hub/{app.py,store.py,security.py,cli.py,__main__.py}, templates/, static/, requirements.txt, tests/, README.md.
Write failing tests then implement: explicit supported-library registry, physical item data model, due/pickup date sorting, library filters, empty unconnected state (not misleading zero loans), encrypted per-library secrets, PBKDF2/scrypt admin-password hashing, signed secure/HttpOnly/SameSite cookies, CSRF-protected mutations, no sensitive logging or third-party assets. Store latest successful snapshot transactionally only on COMPLETE successful sync; retain and prominently mark stale data after failures. Do not seed demo items. Authentication required for all private data; health endpoint contains no private data. Host and origin allowlists; disable forwarded-header trust except loopback. CLI creates password/connects libraries through getpass, no password command arguments. Rate-limit login and sync; one background worker, no overlapping syncs, hourly automatic refresh, graceful shutdown. Unit tests include failed-sync retention, no unknown parse->empty success, credential encryption, login, logout, CSRF, XSS, filtering and date sorting. Test fixtures explicitly synthetic and restricted to tests.
Run isolated venv pytest; commit only source, never data/secrets/.venv. Do not deploy in this task.

## Task 2: Connector
Files: hub/connector.py, tests/test_connector.py, research/ report.
Use inspected real public login HTML/JS evidence. Only POST login; all circulation operations GET. Restrict destinations to exact HTTPS library origins; never follow credentials to foreign host. Enforce request timeout and bounded pagination, dedupe stable item ids and compare advertised total against collected entries. Separate physical loans/holds from ebooks. Reject challenge pages, registration, missing authentication, unknown schema, malformed dates and partial results; never translate them into successful empty snapshots. Limit auth retries to avoid card lockouts. If real interface unavailable, fail explicitly and document not yet verified rather than inventing HTML/state fields. Integrate with Task 1. Re-run all tests, separate spec and quality review before deployment.

## Task 3: Private deployment
Files: deploy/library-hub.service, deploy/nginx-library-hub.conf, deploy/start script; runtime under ~/.local/share/library-hub (0700).
Inspect ports/available network first. Use systemd user service with restart and boot via linger if available. Bind backend only 127.0.0.1:8731. LAN nginx HTTPS only 192.168.5.29:9443, deny non-home-subnet sources, self-signed IP-SAN TLS certificate generated locally; do not alter existing OMV nginx configuration beyond additive validated file. Prefer VPN URL with valid Tailscale HTTPS. Add dedicated private Tailscale Serve --https=9443 to loopback without resetting existing Serve/Funnel services. Do not enable Funnel, alter routing, expose on all addresses, or change other services. Read back exact systemd, nginx and Serve config. Verify listeners, HTTP unauthenticated denial, TLS responses through LAN+Tailscale and browser rendering. State VPN end-to-end client verification requires user's device if not testable locally. Document LAN certificate trust and DHCP address limitation.

## Task 4: Account acceptance gate
User executes private local CLI to set dashboard password and connect three accounts without revealing secrets to assistant. Only mark each connector validated after actual authenticated loans/holds, dates, pagination counts and physical filtering checked. Without credentials, report deployment completed but live account syncing unverified; never claim completed product. No renewals, cancellation or other account changes.
