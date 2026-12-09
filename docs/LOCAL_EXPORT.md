# Local read-only reminder export, schema v1

## Exact CLI and Python API

```sh
cd /tank/Projects/Hermes/library-hub-household
./hubctl export
# Non-interactive, JSON only on stdout. Uses LIBRARY_HUB_DATA_DIR if set.
```

```python
from hub.cli import export_snapshot
snapshot = export_snapshot()  # dict, same schema as CLI JSON

# Optional explicit state directory / dependency injection:
from pathlib import Path
from hub.store import Store
snapshot = export_snapshot(Store.open_readonly(Path('/your/private/state')))
```

No portal exposure, web login, dashboard password, library login, sync, network,
secret decryption or encryption-key access is needed. Run as the Unix user that
owns the application’s private state directory and database. The readonly opener
rejects symlinks, foreign owners, group/other permission bits and hard-linked
database files, and uses SQLite `mode=ro` + `query_only`. It does not create a
missing state directory or repair permissions. Missing state / invalid
permissions produce a nonzero CLI exit with a fixed nonsecret stderr message.

Export reads metadata and item rows in **one SQLite read transaction**. It never
updates attempts, creates sessions, syncs, or accesses credential ciphertext in
its SQL result. It still works if `fernet.key` is unavailable. A successful export
(exit 0) only means that saved local data was read; it does **not** imply that a
library is connected, current, or successfully synchronized.

## Exact JSON shape (type notation, not example account data)

```text
{
  "schema_version": 1,
  "exported_at": string,                 # UTC ISO 8601, +00:00
  "libraries": [                        # enabled registered libraries, aggregated across cards
    {
      "library_id": string,                 # registered catalog ID
      "name": string,
      "connected": boolean,
      "last_attempt": string | null,    # UTC ISO 8601
      "last_success": string | null,    # UTC ISO 8601
      "stale": boolean,
      "error_code": string | null,
      "error": string | null            # fixed safe message, never upstream text
    }
  ],
  "items": [                            # eligible loans + holds, including unclassified
    {
      "library_id": string,                 # registered catalog ID
      "library_name": string,
      "kind": "loan" | "hold",
      "title": string,
      "status": string,
      "due_date": "YYYY-MM-DD" | null,
      "pickup_deadline": "YYYY-MM-DD" | null,
      "item_id": string | null,
      "author": string | null,
      "pickup_location": string | null,
      "queue_position": integer | null,
      "format": string | null,
      "source_url": string | null,
      "material_scope": "physical" | "unclassified",
      "card_id": string,                 # optional v1 extension
      "card_label": string               # optional v1 extension
    }
  ]
}
```

`items` sorts by `due_date` or `pickup_deadline` ascending, missing dates last.
Dates are library calendar dates in `America/Los_Angeles`, not UTC instants.
Loans use `due_date`; holds use `pickup_deadline`. Missing deadlines are unknown,
not an instruction to assume today. `queue_position` is nonnegative if known.
`source_url` is validated against the registered provider’s exact canonical
whitelist: BiblioCommons permits null or the registered catalog origin plus
`/v2/checkedout` for loans or `/v2/holds` for holds; Mountain View Vega requires
the exact registered public catalog origin `https://librarycatalog.mountainview.gov/`.
No query, token, credentials, or account URL is allowed. `card_id` and
`card_label` are optional nonsecret v1 extensions; labels identify household
cards and are not card numbers. Current exports emit `material_scope`; consumers
of older v1 data should treat its absence as `physical`. `unclassified` items
remain visible with a warning and belong to Other, not a guessed physical format. Text fields are capped at 2000 characters and
Unicode control/format characters (including ANSI escape and bidi controls) are
removed. Unrecognized stored fields are not exported. Unknown provider error
codes/messages become the fixed `SyncFailed` code/message.

Possible error codes are `NotConfigured`, `ConnectorUnavailable`,
`IncompleteSnapshot`, `InvalidSnapshot`, `SyncFailed`, and `SyncInProgress`.
The last code also makes an interrupted sync stale until a later success/failure
is recorded. Last successful rows are preserved during failed/partial syncs.
Older-than-two-hour snapshots are marked stale independently of error status.

## Planner adapter

`hub.reminders.plan_export_reminders(snapshot, now, delivered_fingerprints=())` consumes this exact flat `libraries` + `items` schema, groups items by `library_id`, and normalizes ready-hold statuses. It honors both the export's `stale` flag and the strict two-hour age boundary. It excludes unclassified records from item alerts and warns about them. It returns text plus candidate fingerprints only; callers must record delivery only after an explicit delivery acknowledgment. Unconnected libraries are silent, and stale cached urgent records remain labeled and actionable.

## Reminder formatter responsibilities

- Inspect each item’s matching library status; an empty list with
  `last_success=null` is **not** evidence of zero loans/holds.
- Avoid claiming stale data is current or repeatedly sending failure notices.
- Use Los Angeles calendar comparisons for due/pickup decisions.
- Escape Markdown, suppress Discord mentions (including `@everyone`), enforce
  message lengths and deduplicate sends in the downstream formatter/scheduler.
  The export is sanitized JSON, **not preformatted Discord-safe text**.
- This export includes private reading titles. Send only to the intended private
  destination; do not log/store it publicly. There are no credentials, cookies,
  session tokens, CSRF tokens, dashboard hashes or raw provider errors in it.

This module does not send Discord messages, register cron jobs or open the portal.
No reminder delivery or scheduling is activated by this export. Original Palo Alto,
San José, and Sunnyvale authenticated reads succeeded; a prior Santa Clara County
attempt failed. One separately authorized Mountain View staged read returned
0 loans and 1 unclassified waiting hold, with no pickup deadline or independent
native totals; it was not a production sync. No further account calls are
authorized without fresh explicit consent.
