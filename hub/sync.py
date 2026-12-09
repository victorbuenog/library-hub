"""Nonoverlapping sync across CLI, manual refresh and the hourly worker."""
from contextlib import contextmanager
import fcntl
import os
import threading

from hub import providers
from hub.providers import require_library
from hub.store import private_file


class SyncBusy(Exception):
    pass


@contextmanager
def sync_lock(store):
    fd = private_file(store.directory / 'sync.lock')
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncBusy('A sync or credential update is already in progress') from None
        yield
    finally:
        os.close(fd)


ERRORS = {
    'NotConfigured': 'Account not connected. Use the local setup command.',
    'ConnectorUnavailable': 'Live library connector could not complete this sync. Check local account setup or try again later.',
    'IncompleteSnapshot': 'Incomplete library response; previous snapshot retained.',
    'InvalidSnapshot': 'Invalid library response; previous snapshot retained.',
    'SyncFailed': 'Library sync failed; previous snapshot retained. Check account setup or try later.',
}


class SyncService:
    def __init__(self, store, connector=None):
        self.store = store
        self.connector = connector or providers.fetch_snapshot

    def sync(self, library_id=None, *, card_id=None):
        results = {}
        with sync_lock(self.store):
            any_success = False
            registry = self.store.libraries()
            if card_id is not None:
                with self.store.connection() as con:
                    selected = self.store._require_card(con, card_id, include_disabled=False, library_id=library_id)
                libraries = [selected['library_id']]
            else:
                libraries = ([require_library(library_id, registry)]
                             if library_id is not None else list(registry))
            active = self.store.cards()
            for identifier in libraries:
                members = [card for card in active if card['library_id'] == identifier
                           and (card_id is None or card['card_id'] == card_id)]
                configured = [card for card in members if card['connected']]
                # Legacy default placeholders report NotConfigured, but are never
                # contacted when a configured partner exists. Paused cards are
                # excluded entirely; their credentials/state remain untouched.
                targets = configured or [card for card in members if card['is_default']]
                card_results = {}
                for card in targets:
                    cid = card['card_id']
                    self.store.record_card_attempt(cid)
                    try:
                        credentials = self.store.get_card_credentials(cid)
                        if self.connector is providers.fetch_snapshot:
                            snapshot = self.connector(identifier, credentials, libraries=registry,
                                                      catalogs=self.store.catalogs())
                        else:
                            # Injected connectors retain the legacy two-argument API.
                            snapshot = self.connector(identifier, credentials)
                        self.store.save_card_snapshot(cid, snapshot)
                        any_success = True
                    except Exception as error:
                        # No upstream text, identifiers or secret material enters
                        # logs/results/state. Each failure retains ONLY its rows.
                        code = type(error).__name__ if type(error) in (
                            providers.NotConfigured, providers.ConnectorUnavailable,
                            providers.IncompleteSnapshot, providers.InvalidSnapshot,
                        ) else 'SyncFailed'
                        self.store.record_card_failure(cid, code, ERRORS[code])
                        card_results[cid] = {'ok':False, 'error_code':code, 'error':ERRORS[code]}
                    else:
                        card_results[cid] = {'ok':True, 'error_code':None, 'error':None}
                failures = [result for result in card_results.values() if not result['ok']]
                result = dict(failures[0]) if failures else {'ok':True, 'error_code':None, 'error':None}
                if not card_results:
                    result = {'ok':False, 'error_code':'NotConfigured', 'error':ERRORS['NotConfigured']}
                # Keep the exact legacy single-default result shape.
                if len(card_results) > 1 or any(cid != identifier for cid in card_results):
                    result['cards'] = card_results
                results[identifier] = result
            if any_success:
                # The same lock protects snapshot replacement, reconciliation,
                # and in-flight cover writes across app and CLI processes.
                try:
                    from hub.covers import PrivateCoverCache, active_cover_plans
                    cache = PrivateCoverCache(self.store.directory)
                    try:
                        cache.reconcile(active_cover_plans(self.store))
                    finally:
                        cache.close()
                except Exception:
                    pass  # Cache failure must never turn a successful sync into failure.
        return results


class SyncWorker:
    """One daemon per process; a file lock also serializes multiple processes."""
    def __init__(self, service, interval=3600):
        self.service, self.interval = service, interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name='library-hub-sync', daemon=True)

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.service.sync()
            except Exception:
                # Store failures must not leak secrets or kill the scheduling loop.
                pass
            self.stop_event.wait(self.interval)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=2)
