"""Nonoverlapping sync across CLI, manual refresh and the hourly worker."""
from contextlib import contextmanager
import fcntl
import os
import threading

from hub import providers
from hub.providers import LIBRARIES, require_library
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
    'ConnectorUnavailable': 'Live library connector is not integrated yet.',
    'IncompleteSnapshot': 'Incomplete library response; previous snapshot retained.',
    'InvalidSnapshot': 'Invalid library response; previous snapshot retained.',
    'SyncFailed': 'Library sync failed; previous snapshot retained. Check account setup or try later.',
}


class SyncService:
    def __init__(self, store, connector=None):
        self.store = store
        self.connector = connector or providers.fetch_snapshot

    def sync(self, library_id=None):
        libraries = [require_library(library_id)] if library_id else list(LIBRARIES)
        results = {}
        with sync_lock(self.store):
            for identifier in libraries:
                self.store.record_attempt(identifier)
                try:
                    credentials = self.store.get_credentials(identifier)
                    snapshot = self.connector(identifier, credentials)
                    self.store.save_snapshot(identifier, snapshot)
                except Exception as error:
                    # Never persist/log exception messages, traceback or response bodies:
                    # upstream failures may include card numbers, PINs and private data.
                    code = type(error).__name__ if type(error) in (
                        providers.NotConfigured, providers.ConnectorUnavailable,
                        providers.IncompleteSnapshot, providers.InvalidSnapshot,
                    ) else 'SyncFailed'
                    self.store.record_failure(identifier, code, ERRORS[code])
                    results[identifier] = {'ok':False, 'error_code':code, 'error':ERRORS[code]}
                else:
                    results[identifier] = {'ok':True, 'error_code':None, 'error':None}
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
