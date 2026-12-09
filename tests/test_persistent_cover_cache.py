import os
import threading
import time
from pathlib import Path

import pytest
from hub import covers

JPEG = (Path(__file__).parent / 'fixtures/cover.jpg').read_bytes()
ITEM = {'title': 'Synthetic private title', 'author': 'Synthetic private author'}
PLAN = covers.artwork_plan(ITEM)


def test_restart_privacy_validation_and_session(tmp_path, monkeypatch):
    monkeypatch.setattr(covers, 'lookup_artwork', lambda *args: JPEG)
    s = covers.CoverService(tmp_path)
    try:
        page = s.new_page('one', 'grid')
        token = s.register(ITEM, page, 'one', lambda: True)
        assert s.get(token, 'one')[0] == 'pending'
        deadline = time.monotonic() + 3
        while s.get(token, 'one')[0] != 'ready' and time.monotonic() < deadline:
            time.sleep(.01)
        assert s.get(token, 'one') == ('ready', JPEG)
    finally:
        s.stop()
    files = list((tmp_path / 'cover-cache').iterdir())
    assert len(files) == 2
    assert all('Synthetic' not in f.name and f.stat().st_mode & 0o077 == 0 for f in files)
    assert (tmp_path / 'cover-cache').stat().st_mode & 0o077 == 0
    monkeypatch.setattr(covers, 'lookup_artwork', lambda *args: pytest.fail('warm lookup'))
    s = covers.CoverService(tmp_path)
    try:
        valid = [True]
        page = s.new_page('two', 'grid')
        token = s.register(ITEM, page, 'two', lambda: valid[0])
        assert s.get(token, 'one')[0] == 'unavailable'
        assert s.get(token, 'two') == ('ready', JPEG)
        valid[0] = False
        assert s.get(token, 'two')[0] == 'unavailable'
        assert s.register(dict(ITEM, material_scope='unclassified'), page, 'two', lambda: True) is None
    finally:
        s.stop()


def test_expiration_corruption_symlinks_and_limits(tmp_path):
    cache = covers.PrivateCoverCache(tmp_path)
    try:
        cache.put(PLAN, JPEG)
        assert cache.get(PLAN) == JPEG
        _, name = cache._identity(PLAN)
        path = tmp_path / 'cover-cache' / name
        os.utime(path, (time.time() - cache.MAX_AGE - 1,) * 2)
        assert cache.get(PLAN) is None
        cache.put(PLAN, JPEG)
        path.write_bytes(b'bad')
        assert cache.get(PLAN) is None
        path.unlink()
        outside = tmp_path / 'outside'
        outside.write_bytes(JPEG)
        path.symlink_to(outside)
        assert cache.get(PLAN) is None
        cache.put(PLAN, JPEG)
        assert outside.read_bytes() == JPEG and cache.get(PLAN) == JPEG
        path.write_bytes(b'x' * (covers.MAX_IMAGE + cache.HEADER + 1))
        assert cache.get(PLAN) is None
        assert cache.MAX_FILES == 4096 and cache.MAX_BYTES == 2 * 1024**3
    finally:
        cache.close()


def test_cache_rejects_unsafe_directory_and_concurrent_writes(tmp_path):
    cache = covers.PrivateCoverCache(tmp_path)
    other = covers.PrivateCoverCache(tmp_path)
    try:
        threads = [threading.Thread(target=lambda c=c: [c.put(PLAN, JPEG) for _ in range(8)]) for c in (cache, other)]
        for t in threads: t.start()
        for t in threads: t.join()
        assert cache.get(PLAN) == JPEG
    finally:
        cache.close(); other.close()
    (tmp_path / 'cover-cache').chmod(0o755)
    cache = covers.PrivateCoverCache(tmp_path)
    try:
        assert cache.fd is None and cache.get(PLAN) is None
    finally:
        cache.close()


def test_disabled_cache_cannot_acknowledge_discard(tmp_path):
    directory = tmp_path / 'cover-cache'
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    cache = covers.PrivateCoverCache(tmp_path)
    try:
        assert cache.fd is None
        assert cache.discard_image(PLAN, 'a' * 64) is False
        assert not (directory / '.bad').exists()
    finally:
        cache.close()


def test_multicard_sync_failure_restart_and_inflight(tmp_path, monkeypatch):
    from hub.store import Store
    from hub.providers import Credentials, LibraryItem, Snapshot
    from hub.sync import SyncService
    store = Store(tmp_path / 'private')
    store.set_credentials('paloalto', Credentials('first', 'pin'))
    other = store.add_card('paloalto', 'Other', Credentials('second', 'pin'))
    item = LibraryItem('loan', 'Synthetic title', 'out', item_id='id', author='Synthetic author', format='BK')
    store.save_snapshot('paloalto', Snapshot((item,)))
    store.save_card_snapshot(other, Snapshot((item,)))
    plan = covers.artwork_plan(store.read_snapshot()['items'][0])
    cache = covers.PrivateCoverCache(store.directory)
    cache.put(plan, JPEG)
    assert cache.get(plan) == JPEG
    service = SyncService(store, lambda *_: Snapshot(()))
    assert service.sync(card_id='paloalto')['paloalto']['ok']
    assert cache.get(plan) == JPEG  # second card still references the same plan
    def fail(*_):
        raise RuntimeError('synthetic failure')
    assert not SyncService(store, fail).sync(card_id=other)['paloalto']['ok']
    assert cache.get(plan) == JPEG
    started, finish = threading.Event(), threading.Event()
    def lookup(*_):
        started.set()
        assert finish.wait(5)
        return JPEG
    monkeypatch.setattr(covers, 'lookup_artwork', lookup)
    cache._remove_regular(cache._identity(plan)[1])  # Force a lookup already in flight.
    worker = covers.CoverService(store.directory, store)
    try:
        page = worker.new_page('s', 'grid')
        token = worker.register(store.read_snapshot()['items'][0], page, 's', lambda: True)
        assert worker.get(token, 's')[0] == 'pending'
        assert started.wait(5)
        assert service.sync(card_id=other)['paloalto']['ok']
        finish.set()
        deadline = time.monotonic() + 5
        while token in worker.pending and time.monotonic() < deadline:
            time.sleep(.01)
        assert cache.get(plan) is None
    finally:
        finish.set()
        worker.stop()
        cache.close()
    again = covers.PrivateCoverCache(store.directory)
    try:
        assert again.get(plan) is None
    finally:
        again.close()


def test_reconcile_expiry_legacy_and_bounded_cache(tmp_path, monkeypatch):
    cache = covers.PrivateCoverCache(tmp_path)
    try:
        assert cache.MAX_AGE == 21 * 86400
        cache.put(PLAN, JPEG)
        digest, name = cache._identity(PLAN)
        path = tmp_path / 'cover-cache' / name
        original = time.time()
        monkeypatch.setattr(covers.time, 'time', lambda: original + cache.MAX_AGE - 1)
        assert cache.get(PLAN) == JPEG
        monkeypatch.setattr(covers.time, 'time', lambda: original + cache.MAX_AGE + 1)
        cache.reconcile({PLAN})
        assert not path.exists()
        legacy = tmp_path / 'cover-cache' / '0a'
        legacy.write_bytes(b'legacy'); legacy.chmod(0o600)
        cache.reconcile({PLAN})
        assert not legacy.exists()
        monkeypatch.undo()
        monkeypatch.setattr(cache, 'MAX_FILES', 1)
        cache.put(PLAN, JPEG)
        other = covers.artwork_plan(dict(ITEM, title='Different title'))
        cache.put(other, JPEG)
        assert cache.get(PLAN) == JPEG and cache.get(other) is None
    finally:
        cache.close()


def test_blocked_disk_read_does_not_hold_service_lock_and_revalidates(tmp_path, monkeypatch):
    service = covers.CoverService(tmp_path)
    entered, release = threading.Event(), threading.Event()
    valid = [True]
    try:
        page = service.new_page('s', 'grid')
        token = service.register(ITEM, page, 's', lambda: valid[0])
        def slow_get(plan):
            entered.set()
            assert release.wait(5)
            return JPEG
        monkeypatch.setattr(service.disk, 'get', slow_get)
        result = []
        t = threading.Thread(target=lambda: result.append(service.get(token, 's')))
        t.start()
        assert entered.wait(3)
        # A second operation must acquire the service lock before disk finishes.
        finished = threading.Event()
        t2 = threading.Thread(target=lambda: (service.new_page('s', 'other'), finished.set()))
        t2.start()
        assert finished.wait(2)
        valid[0] = False
        release.set(); t.join(3); t2.join(3)
        assert result == [('unavailable', None)]
    finally:
        release.set()
        service.stop()


def test_paused_card_preserves_retained_plan(tmp_path):
    from hub.store import Store
    from hub.providers import Credentials, LibraryItem, Snapshot
    from hub.sync import SyncService
    store = Store(tmp_path / 'private')
    store.set_credentials('paloalto', Credentials('first', 'pin'))
    other = store.add_card('paloalto', 'Other', Credentials('second', 'pin'))
    item = LibraryItem('hold', 'Synthetic title', 'queued', item_id='id', author='Synthetic author', format='BK')
    store.save_snapshot('paloalto', Snapshot((item,)))
    store.save_card_snapshot(other, Snapshot((item,)))
    plan = covers.artwork_plan(store.read_snapshot()['items'][0])
    cache = covers.PrivateCoverCache(store.directory)
    try:
        cache.put(plan, JPEG)
        store.update_card(other, 'Other', False)
        SyncService(store, lambda *_: Snapshot(())).sync(card_id='paloalto')
        assert cache.get(plan) == JPEG
    finally:
        cache.close()
