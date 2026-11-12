# Library Hub — private foundation

A local FastAPI/Jinja/SQLite dashboard for **physical loans and holds** from
Palo Alto City Library (`paloalto`), San José Public Library (`sjpl`), and
Sunnyvale Public Library (`sunnyvale`). Responsive, local CSS; no JavaScript,
CDNs, third-party assets, renewal actions, or cancellation actions.

**Current limit:** the foundation deliberately has **no working live library
connector**. Connected accounts return `ConnectorUnavailable`; unconnected
accounts return `NotConfigured`. No successful empty snapshots or example items
are substituted. The UI distinguishes “not connected / awaiting first sync”
from an actual successful empty snapshot. Fixture data exists only in tests.

## Install and verify (Python 3.13)

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip check
.venv/bin/python -m pytest tests/test_hub.py tests/test_security_cli.py -q
.venv/bin/python tests/smoke.py
```

`requirements.lock` records the exact installed runtime/test dependency versions
used on Linux/aarch64. It is a version lock, **not a hash-verified supply-chain
lock**. The smoke script launches a temporary loopback HTTPS uvicorn process,
creates test-only credentials through real hidden PTY prompts, checks the UI,
authentication, CSRF, failure states, and logout, then stops it and removes the
temporary state/certificate. It does not deploy services or modify live state.

The current Starlette TestClient emits an `httpx` deprecation warning; tests still
pass. Concurrent connector/deployment work may add its own tests separately; the
command above verifies the foundation-owned suite explicitly.

## Private local setup

Run as the same local user and with the same data directory that will run the
app. **Only enter credentials interactively at these terminal prompts.** Do not
put passwords/PINs/card numbers in environment variables, command arguments,
shell history, chat, HTTP requests, or files inside the source tree.

```sh
./hubctl admin
./hubctl connect paloalto
./hubctl connect sjpl
./hubctl connect sunnyvale
./hubctl status
./hubctl sync             # exit 1 is expected while connectors are unavailable
./hubctl sync paloalto
```

`admin` creates or resets the dashboard password and revokes every session.
It requires at least 14 characters. `connect` hides both card and PIN input and
encrypts them before storage. Reconnecting clears that library’s previous
snapshot to prevent accidentally showing another patron’s records. Account
changes and syncs share the same nonblocking process lock. A busy operation
fails safely; retry later. Non-interactive credential input is rejected.

## Running the backend (not deployment)

The ASGI entrypoint is **`hub.app:app`**, and the supplied launcher binds only to
**127.0.0.1:8731**:

```sh
./hubctl serve
# Equivalent backend command:
.venv/bin/python -m uvicorn hub.app:app --host 127.0.0.1 --port 8731 \
  --proxy-headers --forwarded-allow-ips 127.0.0.1 --no-access-log
```

This plain-HTTP loopback backend is for a separately managed **HTTPS reverse
proxy** (nginx on the LAN / Tailscale Serve). Do not expose its port to the LAN
or Internet. Secure cookies intentionally do not support browser login over
plain HTTP. No service units, firewall rules, nginx configuration, certificates,
or Tailscale settings are installed by this project. Deployment templates are
owned by a separate workstream.

Default allowed Hosts (ports are handled by the Host middleware):

- `127.0.0.1`
- `localhost`
- `192.168.5.29`
- `omv-minecraft-node.tail08de93.ts.net`

Default trusted POST origins:

- `https://192.168.5.29:9443`
- `https://omv-minecraft-node.tail08de93.ts.net:9443`

Override with comma-separated, explicit allowlists:

```sh
export LIBRARY_HUB_ALLOWED_HOSTS='127.0.0.1,localhost,192.168.5.29,omv-minecraft-node.tail08de93.ts.net'
export LIBRARY_HUB_TRUSTED_ORIGINS='https://192.168.5.29:9443,https://omv-minecraft-node.tail08de93.ts.net:9443'
export LIBRARY_HUB_DATA_DIR="$HOME/.local/share/library-hub"
```

Origins must be exact HTTPS scheme/host/port origins without a trailing slash or
path. Add the exact public HTTPS origin if Tailscale Serve uses a different
port. Requests with an untrusted/missing Origin or CSRF token cannot sign in,
refresh, or sign out. The proxy must preserve the external Host and Origin and
must set forwarded headers itself; do not trust client-supplied forwarding
headers. The backend trusts forwarded headers only from loopback in the launcher.

## Persistence and sync behavior

- Data directory: `LIBRARY_HUB_DATA_DIR`, default
  `~/.local/share/library-hub`, mode **0700**; database/key/lock files **0600**.
  Unsafe final-component symlinks, foreign owners and linked private files are
  rejected. The directory must reside on a local filesystem supporting SQLite
  transactions and POSIX `flock`.
- Credentials are Fernet-encrypted with a locally generated `fernet.key`.
  The dashboard password uses salted scrypt (`N=131072`, `r=8`, `p=1`).
  Opaque, random session tokens are stored only as SHA-256 hashes in SQLite.
- Every process attempts a sync on application startup and hourly afterward.
  A shared `sync.lock` prevents overlapping CLI/manual/worker/account writes.
  Multiple ASGI workers are unnecessary; run one worker to avoid duplicate
  scheduling attempts. The worker contains no fake provider or demo data.
- A connector supplies a **complete** loans-and-holds snapshot for one library.
  Validation happens before writes; deletion/insertion and success metadata
  commit in one SQLite transaction. Failures and partial/invalid snapshots
  preserve that library’s previous successful snapshot and mark it stale.
  Other libraries can still succeed independently.
- Attempt/success timestamps are UTC; item deadlines are calendar dates in
  `America/Los_Angeles`. Date-only values are never interpreted as midnight UTC.
  Items sort by due date or pickup deadline, missing dates last, with a library
  filter. Snapshots older than two hours are also marked stale.
- Error records contain fixed safe messages/codes, not upstream errors, HTML,
  response bodies, tracebacks, credentials, or URLs.

## HTTP surface and protections

Before setup, `/setup` contains only local terminal instructions. `/` redirects
to setup/sign-in. `/api/items[?library=paloalto|sjpl|sunnyvale]` and `/api/status`
require an authenticated session, even before an administrator exists. Only
`POST /login`, `POST /refresh`, and `POST /logout` mutate web state; each requires
a session-bound CSRF token and trusted Origin. There is **no HTTP credential
management endpoint**. `/healthz` exposes only `{"status":"ok"}`.

Session cookies are always Secure, HttpOnly, SameSite=Strict, host-only,
path `/`, and expire after eight hours (pre-login sessions after 15 minutes).
Successful login rotates the session. Logout deletes it server-side. All pages
and responses use no-store, restrictive CSP, no-referrer, and anti-framing
headers. Jinja HTML autoescaping is enabled. Request bodies are limited to
8192 bytes including chunked input; query strings to 2048 bytes; total header
bytes to 16384. URL-encoded forms only; duplicate fields are rejected. Login,
refresh, and overall requests have database-backed rate limits across processes.
Configure connection timeouts and additional denial-of-service protection at
the HTTPS proxy; this is not an Internet-facing hardened service.

## Connector handoff

Implement **`hub.providers.fetch_snapshot(library_id: str, credentials:
Credentials) -> Snapshot`**, or inject a synchronous callable with that signature
into `SyncService(store, connector=...)` / `create_app(..., connector=...)`.
The default implementation currently raises `UnknownLibrary` for unsupported
IDs and `ConnectorUnavailable` for every supported ID. The sync layer checks
for locally configured credentials first and records `NotConfigured` if absent.

```python
@dataclass(frozen=True)
class Credentials:
    card_number: str       # repr=False
    pin: str               # repr=False

@dataclass(frozen=True)
class LibraryItem:
    kind: Literal['loan', 'hold']
    title: str
    status: str
    due_date: date | None = None
    pickup_deadline: date | None = None
    item_id: str | None = None
    author: str | None = None
    pickup_location: str | None = None
    queue_position: int | None = None

@dataclass(frozen=True)
class Snapshot:
    items: tuple[LibraryItem, ...]
    complete: bool = True
```

A successful snapshot must include **all physical loans and holds**, including
all pagination and holds that are not yet ready. No eBooks/eAudio/digital items.
Use `date` (not `datetime` or strings) for date fields; `local_date` normalizes
aware datetimes into Los Angeles dates or preserves date-only values. Loans use
`due_date`; holds use `pickup_deadline` only when reported, never an invented
deadline. Missing dates are `None`, not guesses. IDs must be unique within kind
when supplied. Text fields have length caps; snapshots are capped at 10,000
items. `Snapshot((), complete=True)` is valid **only after verifying a genuinely
successful complete empty account response**. Raise on login failures, parsing
uncertainty, pagination gaps, unexpected response formats, or unsupported
physical/digital discrimination; alternatively return `complete=False` for a
known incomplete response. Never treat partial success as complete. Connector
exceptions are sanitized by the sync boundary.

The connector must bound all network timeouts, response sizes and pagination,
and must not log secrets or automate renewal/cancellation. Sync calls run in a
thread; the foundation cannot forcibly kill a hung connector. Graceful worker
shutdown waits briefly, so enforcing connector timeouts is required.

## Security and backup limits

This is a single-household dashboard, not multi-user hosting. Anyone who can
read both the database and its Fernet key can decrypt the saved credentials;
root or the app user can access private state. Encryption protects accidental
plaintext exposure, not a compromised host. Loan/hold titles, sync metadata and
session/CSRF state are stored locally in plaintext SQLite and protected by Unix
permissions. Use encrypted disks/backups if you need those protected at rest.

Back up the entire private directory while the app is stopped (or use SQLite’s
backup API and save the matching key). Never commit it. Losing the key makes
credentials unreadable; startup fails closed rather than silently replacing a
missing key for an existing database. Restore the matching key or start a new
private state directory and reconnect locally. There is no remote password
recovery, credential upload, automatic key rotation or live library integration
in this foundation.
