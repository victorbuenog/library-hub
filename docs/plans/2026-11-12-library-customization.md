# Library customization and media-first dashboard implementation plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Make libraries manageable in Settings while prioritizing loans/holds and combinable library/media filters, without losing any existing data.

**Architecture:** Develop in `/tank/Projects/Hermes/library-hub-customization`, an isolated source copy with a symlink to the existing virtualenv. Do not edit/deploy the working `/tank/Projects/Hermes/library-hub` or touch production runtime state until reviews and tests pass. Add an SQLite library registry, seed the existing three catalogs idempotently, and use it for storage, sync, exports, and views. Only support the existing BiblioCommons provider; accept validated exact HTTPS catalog origins rather than arbitrary external URLs. Native HTML details/forms preserve the no-JavaScript security policy.

**Tech Stack:** Python 3.13, FastAPI, Jinja, SQLite, HTTPX, pytest, optional Playwright/Chromium smoke.

## Frozen contracts and constraints

- Existing Palo Alto, San José, Sunnyvale entries, enabled state, credentials, encryption key, password, sessions, snapshots and timestamps survive migration unchanged. Never delete records to hide or rename a library. No destructive removal endpoint.
- New module `hub/libraries.py` exports `validate_catalog_id(value)->str`, `parse_catalog_url(value)->str` (returns catalog ID), and `validate_library_name(value)->str`. Invalid inputs raise fixed-message ValueError, never echo raw input. IDs: lowercase ASCII DNS label, 1–63 chars, starts with letter, ends alphanumeric, interior alphanumeric/hyphen; reject operational/reserved subdomains (gateway, api, www, secure, auth, sso, assets, cdn, help, support, login). Catalog URL must exactly match `https://<validated-id>.bibliocommons.com` with optional trailing slash and no credentials, query, fragment, port, extra subdomain, whitespace or paths. Names: nonblank, at most 120 characters, no control/surrogate characters. Limit registry to 100 entries.
- `providers.LIBRARIES` remains the default seed mapping for compatibility. `require_library(id,libraries=None)` validates membership in supplied mapping, defaulting to seeds. `fetch_snapshot(id,credentials,*,libraries=None)` likewise accepts optional explicit registry; do not loosen the default provider boundary for unregistered IDs.
- Store methods:
  - `libraries(include_disabled=False)->dict[id,name]`.
  - `library_definitions(include_disabled=True)->list[dict]` with `library_id,name,catalog_url,enabled` (bool).
  - `require_library(id,*,include_disabled=False)->str`; UnknownLibrary on unregistered/disabled selection.
  - `add_library(name,catalog_url)->id`; no network activity; duplicates raise ValueError; insert matching library_state atomically.
  - `update_library(id,name,enabled:bool)->None`; metadata-only, sync-lock serialized, no credential/snapshot deletion.
  - `status(include_disabled=False)`, `items(library_id=None,*,include_disabled=False)`, `read_snapshot(include_disabled=False)` retain previous shapes plus optional safe state enabled flag. Defaults include only enabled libraries; renamed display names resolve at read time without rewriting snapshots. Preserve coherent read_snapshot transaction and read-only export without encryption-key access.
- Saving credentials remains the separate existing POST `/settings/{library_id}`; support registered IDs, including disabled catalogs. Only the explicit credential-change flow retains its existing snapshot clearing semantics. Rename/hide do not call it.
- Sync uses enabled registered libraries; disabled ones are never contacted. Export excludes disabled libraries/items but leaves stored rows intact. CLI connect/sync support registered additions; no hardcoded argparse seed choices. Reminder/export schema remains version 1, safe names and canonical source URLs; no secrets or hidden-library ghost records.
- BiblioCommons low-level fetch accepts a validated catalog ID (explicit caller-selected origin). Extend gateway URL path validation to the same syntax. Preserve exact host/origin and read-route checks, no gateway redirects, one credential POST, bounded immediate same-catalog SSO GET, no external website SSO token forwarding, fresh authenticated owned-account identity, completeness, physical scope, deadline budgets, context-local HTTP log privacy, stale retention. Do not save raw authenticated provider fixtures or make external account mutations.
- UI: `/settings/libraries/add` POST takes name,catalog_url,csrf_token. `/settings/libraries/{library_id}` POST takes name,enabled (`true`/`false` exactly),csrf_token. Both require existing admin/session/CSRF/trusted Origin, bounded form fields and safe fixed errors. Handle SyncBusy as friendly 409. Declare add route before variable route. No password/PIN echo. Forms for metadata and credentials are separate. Duplicate add points users to existing settings without replacing anything. Disabled entries are visible in Settings and can be re-enabled.
- Media module `hub/media.py`: `MEDIA_TYPES={'books':'Books','audio':'CDs & audio','video':'Movies & video','other':'Other'}` and `media_category(format)->key`. Pure conservative explicit code mapping; no guessing from title. Map live BK->books, MUSIC_CD->audio, BLURAY/NONSTANDARD_VIDEO->video; unknowns ->other and never drop them from All. Include standard book/CD/audiobook/DVD/Blu-ray format aliases. Display format in rows.
- Query `media` accepts absent/empty (All), books,audio,video,other; invalid ->400. Combine it with selected enabled `library` in dashboard and `/api/items`; library links preserve media and vice versa. Context provides media_types,selected_media,filter_url(library=None,media=None),summary_counts,any_attention and existing csrf_token/items/states/libraries/selected/today/has_snapshot/notice. `filter_url` encodes query safely. Summary counts refer to currently visible items.
- Dashboard first screen: compact neutral-media intro, library filter, media filter, loans/holds collection and counts. Place status cards after collection in native `<details id="library-status">` without open. Preserve meaningful empty/unconfigured/stale states; compact visible stale/unverified warning when needed, detailed errors/timestamps collapsed. Native keyboard-accessible summary and responsive CSS; no JavaScript, external assets or changed CSP. Replace book-only “next read/reading list” and hardcoded footer catalog list with medium-neutral copy.

## Task 1: Validate catalog definitions (backend owner)
Files: create hub/libraries.py; create tests/test_library_registry.py.
Write failing tests for exact valid origins/IDs, reserved hosts, malicious URL forms, controls, names and duplicate behavior. Run focused pytest and show failure before implementation. Implement the frozen pure validators. Verify accepted example `parse_catalog_url('https://seattle.bibliocommons.com/') == 'seattle'`; reject foreign host, userinfo, encoded delimiters, IPs, localhost, ports and provider-mismatch URL.

## Task 2: Add non-destructive registry migration and Store access (backend owner)
Files: hub/store.py; tests/test_library_registry.py.
Write migration tests using isolated legacy-schema fixtures. Create registry table additively, seed default definitions with INSERT OR IGNORE, never overwrite existing custom names/enabled state on reopen. Add the frozen Store APIs and retain existing store behavior for default seeds. Serialize updates with sync_lock. Verify rename/hide/re-enable preserve credential ciphertext, password hash, sessions, raw item rows and snapshot timestamps byte-for-byte. Test duplicate IDs, registry limit, all disabled and invalid IDs. Verify readonly export access never opens key.

## Task 3: Thread registry through adapters/sync/export/CLI (backend owner)
Files: hub/providers.py, hub/sync.py, hub/cli.py; new backend integration tests.
Write failing custom-library integration tests using a mock connector only. Use registry for default provider membership, enabled sync iteration, canonical source URL/name validation, CLI registered selections and sanitized exports. Feed the actual export into plan_export_reminders; disabling filters the library and its records without changing stored rows. Keep seed-only legacy provider calls valid. Run existing full tests and distinguish temporary UI failures until integration owner is ready.

## Task 4: Extend catalog connector allowlist (connector owner)
Files: hub/bibliocommons.py, tests/test_bibliocommons.py only.
Write tests with a synthetic fourth catalog, matching state/library identity, SSO, gateway paths and complete physical snapshots. Replace fixed three-domain restrictions with frozen validated catalog syntax, importing validate_catalog_id from hub.libraries. Preserve existing sensitive-route/redirect/security behavior. Add negative malformed/reserved catalog IDs and malicious gateway routes. No real catalog credentials/network calls. Run connector suite; request independent spec review then security review.

## Task 5: Media categorization and combined filters (UI owner)
Files: create hub/media.py; hub/app.py; new tests/test_portal_customization.py.
Write parameterized mapping tests and dashboard/API tests for the current real format codes, unknowns, empty filters, invalid selectors, combined filters, preservation of URL selections and disabled catalog rejection. Use mocked snapshots only, no production records. Implement the frozen context and helper contract. Preserve API auth and existing exact-item/secret safety expectations.

## Task 6: Settings management and loans-first dashboard (UI owner)
Files: hub/app.py, templates/settings.html, templates/dashboard.html, templates/base.html, hub/static/style.css; portal tests.
Write failing tests for auth/Origin/CSRF on add/update, current seed names retained, duplicate/error handling, independent credential/metadata forms, all-disabled UI and add/re-enable behavior. Implement forms using the frozen Store API. Add collapsed status details after the collection, compact attention warning, counts, source format labels and neutral-media wording. Test DOM order and lack of default open, combined links, no secret echo and XSS escaping of names. Run existing portal tests and record any contract mismatch instead of changing another owner's files.

## Task 7: Review and browser acceptance (parent integration owner)
Run all tests from staging with `.venv/bin/python -m pytest -q` and isolated HTTPS native Chromium smoke. Require independent spec compliance review first, then quality/security review; fix important findings and repeat. Extend browser smoke to native add/rename/hide/re-enable, both filters, unknown media, keyboard-toggle details, desktop/mobile layout and real form Origin behavior. Test synthetic nondefault library against mocked connector without live credential submission. Browser screenshots/fixtures must contain synthetic content only. Verify no network/secret/security regression.

## Task 8: Backup, deploy, and verify (parent only)
Before touching live code, compare each changed production source against baseline-source-sha256.json; stop on unexpected concurrent edits. Create a consistent SQLite backup under private runtime backups/ (0700/0600), verify backup integrity and retain original encryption key unchanged; never copy state into project files. Capture nonsecret row/count/credential-ciphertext/password/session integrity hashes for migration comparison, not their values. Stop only library-hub, copy exactly reviewed changed/new source/test/docs paths from staging, restart it, verify active service, additive migration, unchanged key/auth/credentials/items and current successful provider snapshots. Backup source paths for rollback; never restore DB destructively unless explicitly authorized. Leave unrelated services, Tailscale/Funnel handlers, credentials and reminders alone. Check both private HTTPS ingress endpoints and unauthenticated API denial. Read back exact registry/settings rows and stored records before reporting success. Deployment permission timeout means stop and ask user, never bypass.

## Ownership and review rules
Backend owner: libraries.py, store.py, providers.py, sync.py, cli.py, tests/test_library_registry.py and tests/test_registry_integration.py only.
Connector owner: bibliocommons.py and tests/test_bibliocommons.py only.
UI owner: media.py, app.py, templates/settings.html, templates/dashboard.html, templates/base.html, static/style.css, tests/test_portal_customization.py only.
Parent: integration fixes via fresh task/review, docs, smoke, backups, final deployment. No broad git staging/commits: existing live tree has unrelated/uncommitted work; staging has no .git. All helpers use temporary isolated state under TMPDIR. Never change production source or ~/.local/share/library-hub from a subagent.
