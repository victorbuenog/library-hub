# Library Hub Sales

Sales (`/sales`) is an authenticated view. It shows the enabled networks from Settings (regardless of the number or sync state of borrowing cards), and announced sale dates intersecting today through the same day two calendar months ahead, inclusive, using America/Los_Angeles. Day counts are announced sale dates, not an inference about hours. An unconfirmed video label means the source did not explicitly list movies or a video format, not that none are available.

## Coverage

- San José: BiblioCommons public Book Sale category.
- Santa Clara County: BiblioCommons public book-sale search, supplemented by organizer announcements and event-specific details. Independent Friends groups do not all publish in that calendar.
- Sunnyvale: Friends public iCalendar feed, with shopping policies from their sale page.
- Palo Alto and Mountain View: the weekly Hermes public search checks current Friends schedules and public announcements. The initial verified organizer dates in `hub/library_sales.json` remain a fallback. Palo Alto's annual date list does not imply specific hours.
- Other configured networks show an explicit no-source status until a reviewed public source is mapped. Paused networks do not appear.

Official source links are on the listings. Stock and prices are not guaranteed. The preview, payment and price fields distinguish organizer announcements from unknown details. Visit the organizer's listing before leaving home.

## Refresh and privacy

The separate `library-hub-sales.timer` runs a one-shot public refresh Mondays at 8:00 a.m. Pacific. It uses exact HTTPS public feed addresses and no user input or credentials, and writes `public-sales/snapshot.json` under the Library Hub data directory. It fetches a buffer beyond the visible two-month window so that window can continue rolling forward each day. A failed check retains the previous good data and marks it stale immediately; if no refresh runs, automated results older than eight days are also marked stale. Source parsing and visits do not read any patron account. The `library-hub.service` unit, its loan sync cadence and its proxy routes are unchanged.

To inspect the timer: `systemctl --user list-timers library-hub-sales.timer`.
To refresh immediately: `systemctl --user start library-hub-sales.service`.
To remove automatic refresh without affecting loans: `systemctl --user disable --now library-hub-sales.timer`.

A distinct Hermes job, Library Hub Sales — Organizer Discovery, runs Mondays at 8:20 a.m. Pacific after the feed timer. It searches the reviewed organizer websites and publicly accessible Facebook, Instagram and Bluesky accounts for current announcements and sale-specific details. It doesn't use a social login. It records available and inaccessible sources separately, publishes only through the bounded `hub.sale_discovery` validator, and updates `public-sales/discovery.json`; it does not post a message or read patron data. See `SALES_DISCOVERY.md` for the research and publication contract and `hub/sale_discovery_sources.json` for the reviewed scope. The three direct feeds keep running independently even if the discovery job fails.

An Add to Google Calendar link opens Google's new-event form with public sale details and no referrer. The user must review and save; no Calendar login, grant or API write occurs in Library Hub. Multi-day links represent consecutive days as one all-day event; separately linked preview/public sessions preserve exact Pacific times. Events are not updated by Library Hub after saving.

## Verification

Run `python -m pytest -q tests/test_sales.py tests/test_sale_sources.py tests/test_sales_route.py`. `tests/sales_smoke.py` exercises the authenticated feature with synthetic HTTPS state, a real Chromium and a fixed clock. Run it with `LIBRARY_HUB_SMOKE_CHROMIUM` set to an executable Chromium and use the locked portal requirements plus Playwright in an isolated environment. No real patron data is required.
