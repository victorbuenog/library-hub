# Library Hub — private foundation

A local FastAPI/Jinja/SQLite dashboard for physical loans and holds (and warned
unclassified records), initially
including Palo Alto City Library (`paloalto`), San José Public Library (`sjpl`),
and Sunnyvale Public Library (`sunnyvale`). More BiblioCommons catalogs and the
Mountain View Vega connector can be added in Settings. Separate Loans, Holds,
and Calendar tabs use responsive local CSS and same-origin cover polling; there
are no CDNs, third-party browser assets, renewal actions, or cancellation actions.

**Connector status:** authenticated read-only fetches have now succeeded for
Palo Alto, San José, and Sunnyvale with populated physical loans and explicitly
empty holds. Populated holds and live multi-page accounts for those three remain unverified.
A prior Santa Clara County attempt failed; do not assume all catalogs work.
Mountain View synced successfully after the household deployment, though other
record types and an independent native account total remain unverified. Startup,
refresh, and scheduled sync contact enabled configured providers.
Synthetic transport/schema tests cover additional cases but do not prove live
compatibility for them. Unknown schemas, authentication/network failures,
partial responses and invalid dates
fail closed: a failed sync retains the previous snapshot and reports a fixed
safe error. Unconnected accounts report `NotConfigured`. No successful empty
snapshots or example items are substituted. The UI distinguishes “not connected
/ awaiting first sync” from a genuinely successful empty snapshot.


## Grid cover artwork

The user has approved server-side Syndetics and optional MusicBrainz/Cover Art
Archive lookups for all media. This staged change is **not deployed**. For visible
or near-visible grid tiles, the server can use validated library-supplied Syndetics
image metadata when available. This currently supports Palo Alto, San José and
Sunnyvale BiblioCommons records only; existing snapshots need a fresh normal sync
to acquire metadata. Mountain View availability is unknown. Some records and
uncertain formats may still show icons. Public examples include a Barbie DVD and
an Abbey Road CD; these do not establish coverage for any account's collection.

For books and explicitly identified audiobooks with an author, Open Library is
also a fallback. MusicBrainz/Cover Art Archive is an optional music fallback:
it is disabled until the operator configures `MUSICBRAINZ_CONTACT` as a valid,
real maintainer email in the service environment and restarts the service. The
contact prompt timed out and no contact was supplied; do not invent one or send
it in chat. A GitHub URL is not accepted. No automated MusicBrainz lookups occur
without the contact. Matches can be missing or belong to a different edition;
the local format icon remains the fallback. Lookups run in a single throttled background
worker; visible covers appear automatically as lookups complete. Results and failures
are cached in bounded process memory for up to one hour and are lost on restart;
rate-limit bookkeeping uses the existing database.

Open Library can receive a searched title and author; MusicBrainz can receive a
title and creator and the configured contact, and Cover Art Archive an artwork
identifier. Syndetics can receive the validated library-provided image identifiers
and metadata. Each contacted provider can see the server IP address. No library
credentials are sent to these artwork providers, and browsers make only same-origin
requests, not requests to image vendors.

Only the observed matching-ID Archive.org redirect chain and four observed archive hosts are permitted; other archive hosts fail closed. The server resolves public IP addresses and connects to a validated address while verifying TLS against the original hostname. Browser requests remain same-origin; authenticated cover routes are rate-limited and use no-store responses.

## Install and verify (Python 3.13)

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.lock
.venv/bin/python -m pip check
.venv/bin/python -m pytest tests/test_hub.py tests/test_security_cli.py tests/test_export.py tests/test_provider_adapter.py tests/test_bibliocommons.py -q
.venv/bin/python tests/smoke.py
```

`requirements.lock` records the exact installed runtime/test dependency versions
used on Linux/aarch64. It is a version lock, **not a hash-verified supply-chain
lock**. The smoke script launches a temporary loopback HTTPS uvicorn process,
creates test-only credentials through the portal, checks authentication, CSRF,
failure states, and logout, then stops it and removes temporary state/certificates.
Connector network access is explicitly mocked to fail during that smoke; it never
submits synthetic credentials to live catalogs. It does not deploy services or
modify live state.

To exercise native browser form submissions (including browser-generated Origin
headers), run the smoke with Playwright and a local Chromium executable:

```sh
LIBRARY_HUB_SMOKE_CHROMIUM=/absolute/path/to/chrome \
  uv run --no-project --python .venv/bin/python \
  --with playwright --with httpx --with cryptography tests/smoke.py
```

The app uses `Referrer-Policy: same-origin`: cross-origin referrers are suppressed,
but same-origin native form POSTs keep their Origin. Do not use `no-referrer` here;
it makes browsers send `Origin: null`, which the strict CSRF check must reject.
The browser smoke covers first-admin setup, account settings, logout, and login
using isolated synthetic credentials; it never overrides the Origin header.

The current Starlette TestClient emits an `httpx` deprecation warning; tests still
pass. Concurrent connector/deployment work may add its own tests separately; the
command above verifies the foundation-owned suite explicitly.

## Portal setup (recommended)

Open the private HTTPS portal (prefer the Tailscale URL in `deploy/README.md`) and use the one-time `/setup` form to create the dashboard password. After signing in, open **Settings** to enter each library card and PIN; values are encrypted locally, the ordinary Settings page masks card numbers, and credential fields are not prefilled. Choose **Refresh libraries** in Settings or on the dashboard to test read-only access. To deliberately reveal a saved card number and PIN, use its reveal form, re-enter the dashboard password, and submit the authenticated, CSRF-protected POST. Plaintext appears only on the resulting reveal page; returning to Settings hides it. Use a private screen: anyone with access to the app user or shared host may be able to recover credentials. Do not send credentials in chat, put them in a URL, or use the self-signed LAN endpoint unless you have explicitly trusted its locally generated certificate.

Saving credentials only means they are stored; it does **not** prove the library accepted them. Each library remains marked unverified until a successful authenticated sync. The connector has authenticated successfully for Palo Alto, San José, and Sunnyvale loans/empty holds; populated holds and live multi-page accounts remain unverified. Failures are shown explicitly and retain the last complete snapshot. No renewal or cancellation actions are available.

## Manage libraries and media

In **Settings**, use **Add a library** with a display name and the exact catalog
origin, such as `https://seattle.bibliocommons.com`. Validated BiblioCommons
catalogs and the exact Mountain View origin `https://librarycatalog.mountainview.gov/`
are supported; other catalog systems require another connector. Do not paste a
login link, account URL, credentials, or query parameters. Adding a library does
not contact the provider or verify access. Save credentials separately, then use
**Refresh libraries**. Additional catalogs are syntactically supported but remain
unverified until a complete authenticated sync succeeds for that account.

Each library has separate **library settings** and labeled household-card forms.
The primary/default card holds the first account; choose **Add another card**
for a partner instead of overwriting it. Each card has independent credentials,
status and snapshot. Add, rename, pause or re-enable cards in Settings; renaming
or pausing preserves their credentials and snapshots. A paused library also
pauses its cards. Saving credentials does not authenticate them.

Each library has separate **library settings** and **account credentials** forms.
Renaming changes display names without rewriting snapshots. **Hidden & paused**
removes a library from dashboard filters, web data APIs, scheduled syncs, and local
reminder exports, while preserving its credentials and snapshots. Re-enable it in
Settings to restore them. There is no destructive remove/reset action. The three
original catalogs and all existing account data survive the additive migration.
For an existing card, leave either credential field blank to retain that value;
the PIN-only or card-number-only merge is atomic for that card. An actual
credential change archives that card’s old snapshot and hides it until a new
successful sync; it does not erase another card’s snapshot. Initial setup needs
both fields.

The dashboard defaults to the **Loans** tab; **Holds** is a separate tab
(`/?tab=holds`). Choose **List** or **Grid** within either tab. Grid cards show
best-effort artwork through the local server where supported, with media icons as fallback;
no image vendor receives browser requests. Combine the library and card filters with
**Books**, **CDs & audio**, **Movies & video**, or **Other**. Unknown format codes
remain visible under All media/Other; they are never guessed from titles or
silently discarded. Filters preserve each other's selection. Detailed library
connection status, errors, and timestamps are available in the collapsed **Library
status** section below the collection. An incomplete/stale-data notice remains
visible when applicable; displayed counts describe the saved view, not an
assertion that every account is current.

**Calendar** (`/calendar`) shows loan due dates and reported hold pickup
deadlines together. Month navigation preserves library/card/media filters; mobile
uses a readable agenda. Calendar entries show titles only: the first three per
day or undated group are visible, with native **Show N more** disclosure for
additional titles. Dates are Los Angeles calendar dates, repeated copies
remain separate, and missing deadlines appear under **No deadline reported**
without an invented date. `month=YYYY-MM` selects a month; List/Grid and
Loans/Holds links preserve their applicable filters. Unknown formats stay visible.

### Mountain View setup and acceptance gate

In Settings choose **Add Mountain View Public Library**, then save that
library's card/PIN in its separate encrypted account form. Adding the library
does not copy credentials or authenticate it. Never send a PIN in chat. Choose
Refresh libraries to attempt read-only access.

Mountain View remains **experimental, with limited staged-account evidence**.
One newly authorized staged read authenticated and normalized successfully: it
returned 0 loans and 1 waiting hold. The hold had an unknown, unclassified
format, shown under **Other** with a warning, and no reported pickup deadline;
no deadline was inferred. No independent native catalog totals were available,
so these returned counts do not prove completeness or rule out truncation. This
was not a production sync or deployment. Large accounts, populated physical
loans, ready-pickup semantics, and other accounts remain unverified. A failed
sync retains the affected card's previous snapshot and reports a safe error.
The read authorization has been consumed: **no further account calls are
authorized without fresh explicit consent**. See
`research/mountainview-acceptance/REPORT.md` for bounded evidence. Unclassified
items are excluded from reminder item alerts; adding a library activates no
reminders or delivery.

Native-browser customization acceptance (isolated synthetic data; no live catalog
contacts or production state writes):

```sh
LIBRARY_HUB_SMOKE_CHROMIUM=/absolute/path/to/chrome \
  uv run --no-project --python .venv/bin/python \
  --with playwright --with httpx --with cryptography tests/customization_smoke.py
```

Also run `tests/views_smoke.py` with the same command prefix for separate tabs,
List/Grid, leap-month calendar, filters, mobile agenda, and the Mountain View
preset plus an explicitly synthetic sync/export. Run `.venv/bin/python -m pytest -q`
for the full suite. These checks never contact a real patron account.

This checks filters, add/rename/hide/re-enable, opaque data preservation,
keyboard-operated collapsed status, and desktop/mobile layout. Optional
`LIBRARY_HUB_SMOKE_SCREENSHOTS` names a directory for synthetic-only screenshots.

## Optional local administration

The portal is the normal setup path. On pinas, the same owner can alternatively use the hidden-prompt CLI:

```sh
./hubctl admin                 # creates or resets dashboard password
./hubctl connect paloalto      # repeat with sjpl and sunnyvale
./hubctl status
./hubctl sync                  # nonzero exit if any library failed/unconfigured
./hubctl export                # sanitized read-only local JSON for reminders
```

Never put passwords/PINs/card numbers in environment variables, command arguments, shell history, chat, or source files. `connect` targets the library’s default card, encrypts credentials, and archives and clears that card’s old snapshot when credentials change; use Settings to add a separate partner card. A reset of the admin password revokes all sessions. Reminder planning is not scheduled or delivered automatically.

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
- A connector supplies a **complete** loans-and-holds snapshot for one card.
  Validation happens before writes; deletion/insertion and success metadata
  commit in one SQLite transaction. Failures and partial/invalid snapshots
  preserve that card’s previous successful snapshot and mark it stale.
  Other cards, including those at the same library, can still succeed independently.
- Attempt/success timestamps are UTC; item deadlines are calendar dates in
  `America/Los_Angeles`. Date-only values are never interpreted as midnight UTC.
  Items sort by due date or pickup deadline, missing dates last, with a library
  filter. Snapshots older than two hours are also marked stale.
- Error records contain fixed safe messages/codes, not upstream errors, HTML,
  response bodies, tracebacks, credentials, or URLs.

## HTTP surface and protections

Before administrator setup, `/setup` renders the one-time password-creation
form; `/` redirects to setup/sign-in. `/api/items` and `/api/status` require an
authenticated session even before an administrator exists. Item queries accept
an enabled registered `library` ID, `card` ID and a `media` category. Web mutations are
`POST /setup` (one-time), `/login`, `/refresh`, `/logout`,
`/settings/{library_id}` (encrypted account credentials),
`/settings/libraries/add`, `/settings/libraries/{library_id}` (metadata),
`/settings/libraries/{library_id}/cards`, `/settings/cards/{card_id}`,
`/settings/cards/{card_id}/credentials`, and `/settings/cards/{card_id}/reveal`.
The Settings Refresh button uses the same authenticated `/refresh` protections
and rate limit as the dashboard; reveal additionally rechecks the dashboard password.
Every form submission requires a session-bound CSRF token and exact trusted
Origin; settings routes also require an authenticated administrator session.
Settings metadata and credential forms are separate, and metadata changes do
not clear saved account data. These routes are served only through the private
HTTPS ingress; the backend stays on loopback. `/healthz` exposes only
`{"status":"ok"}`.

Session cookies are always Secure, HttpOnly, SameSite=Strict, host-only,
path `/`, and expire after eight hours (pre-login sessions after 15 minutes).
Successful login rotates the session. Logout deletes it server-side. All pages
and responses use no-store, restrictive CSP, `Referrer-Policy: same-origin`,
and anti-framing headers. Jinja HTML autoescaping is enabled. Request bodies are limited to
8192 bytes including chunked input; query strings to 2048 bytes; total header
bytes to 16384. URL-encoded forms only; duplicate fields are rejected. Login,
refresh, and overall requests have database-backed rate limits across processes.
Configure connection timeouts and additional denial-of-service protection at
the HTTPS proxy; this is not an Internet-facing hardened service.

## Local reminder export

`./hubctl export` and importable `hub.cli.export_snapshot()` provide a coherent,
read-only, whitelisted JSON snapshot using Unix ownership/permissions alone.
They never require a web login, load the Fernet key, decrypt credentials, or
perform library network requests. See **docs/LOCAL_EXPORT.md** for the exact
versioned schema and downstream formatter responsibilities. No Discord sender or
scheduler is installed by this foundation.

## Connector handoff

The default domain adapter is **`hub.providers.fetch_snapshot(library_id: str,
credentials: Credentials, *, libraries=None, catalogs=None) -> Snapshot`**. Sync supplies
enabled names and validated provider/origin metadata explicitly; standalone calls
default to the original BiblioCommons seed catalogs. For BiblioCommons it calls
**`hub.bibliocommons.fetch(library_id, credentials.card_number, credentials.pin)`**,
which returns `{'loans': list, 'holds': list}` only after strict identity,
pagination, physical-material and response validation. The adapter maps
`id` → `item_id`, `pickup_by` → `pickup_deadline`, exact date strings → `date`,
and status enums → readable labels. It preserves `format` and allowlisted
canonical `source_url`; known digital formats, unexpected schemas, cross-kind
dates and unsafe source URLs are rejected. Any connector error becomes a fixed
safe `ConnectorUnavailable` error; no upstream message is persisted. Registered
Mountain View entries instead call `hub.vega.fetch` against its exact reviewed
CAS/auth/API origins. That connector validates fresh state/nonce/S256 PKCE,
the native CAS action/service, a single PIN submission, fixed token/JWKS routes,
RS256 ID token, authenticated owned `/me`, both full collection bodies, and
source-backed material/status/date mappings, with uncertain formats explicitly
retained as unclassified rather than guessed. Its source URL is the
canonical public catalog origin, never a ticket/account URL. Provider-aware
registry migration adds columns without rewriting existing protected rows.

You can inject another synchronous callable with the domain signature into
`SyncService(store, connector=...)` / `create_app(..., connector=...)`. Unsupported
library IDs raise `UnknownLibrary` before a network call. The sync layer checks
for configured credentials first and records `NotConfigured` if absent. Live
authenticated validation remains outstanding for additional Mountain View
scenarios and other untested catalogs, not the already verified original three accounts.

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
    format: str | None = None
    source_url: str | None = None
    material_scope: Literal['physical', 'unclassified'] = 'physical'

@dataclass(frozen=True)
class Snapshot:
    items: tuple[LibraryItem, ...]
    complete: bool = True
```

A successful snapshot must include **all eligible physical loans and holds**, including
all pagination and holds that are not yet ready. Known eBooks/eAudio/digital items
are excluded; structurally valid uncertain Vega material is retained as
`unclassified`, visibly warned, and excluded from reminder item alerts.
Use `date` (not `datetime` or strings) for date fields; `local_date` normalizes
aware datetimes into Los Angeles dates or preserves date-only values. Loans use
`due_date`; holds use `pickup_deadline` only when reported, never an invented
deadline. Missing dates are `None`, not guesses. IDs must be unique within kind
when supplied. Text fields have length caps; snapshots are capped at 10,000
items. `Snapshot((), complete=True)` is valid **only after verifying a genuinely
successful complete empty account response**. Raise on login failures, parsing
uncertainty, pagination gaps, unexpected response formats, or unsafe
provider/schema contradictions; alternatively return `complete=False` for a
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
recovery, credential upload or automatic key rotation. Further Mountain View acceptance and any Discord/scheduler activation remain
separate gates.
