"""Synthetic-only multi-card storage, sync and reminder regressions."""
from contextlib import contextmanager
from datetime import date, datetime, timezone
import json
import re
import sqlite3

import pytest

from hub.cli import export_snapshot
from hub.providers import Credentials, LibraryItem, Snapshot, UnknownLibrary
from hub.reminders import plan_export_reminders
from hub.store import Store
from hub.sync import SyncBusy, SyncService, sync_lock


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / 'private')


def snapshot(title='Shared title'):
    return Snapshot((LibraryItem('loan', title, 'out', due_date=date(2026, 11, 13),
                                 item_id='same-provider-id', format='DVD'),))


def raw(store):
    with store.connection() as con:
        return {table: [tuple(row) for row in con.execute(f'SELECT * FROM {table} ORDER BY 1,2')]
                for table in ('accounts', 'library_state', 'items')}


def test_mapping_is_additive_and_reopen_preserves_all_legacy_values(store):
    store.set_credentials('paloalto', Credentials('legacy-number', 'legacy-pin'))
    store.save_snapshot('paloalto', snapshot())
    with store.connection() as con:
        con.execute("INSERT INTO meta VALUES ('test','opaque')")
        con.execute("INSERT INTO sessions VALUES ('opaque','csrf',1,12345.25)")
        con.execute("INSERT INTO rate_limits VALUES ('opaque',5,2)")
        tables = ('meta', 'accounts', 'library_state', 'items', 'sessions', 'rate_limits', 'library_registry')
        before = {t: [tuple(r) for r in con.execute(f'SELECT * FROM {t} ORDER BY 1')] for t in tables}
        # Reproduce a pre-household schema without rebuilding any legacy table.
        con.execute('DROP TABLE library_cards')
    key = (store.directory / 'fernet.key').read_bytes()
    reopened = Store(store.directory)
    with reopened.connection() as con:
        after = {t: [tuple(r) for r in con.execute(f'SELECT * FROM {t} ORDER BY 1')] for t in tables}
        mapping = [tuple(r) for r in con.execute('SELECT * FROM library_cards ORDER BY library_id')]
    assert before == after
    assert (store.directory / 'fernet.key').read_bytes() == key
    assert mapping == [(lid, lid, lid, 'My card', 1, 1) for lid in sorted(store.libraries())]
    assert raw(Store(store.directory)) == raw(store)


def test_add_duplicate_exact_number_scoped_to_library_and_caps(store):
    store.set_credentials('paloalto', Credentials('00123', 'pin'))
    before = raw(store)
    cid = store.add_card('paloalto', 'Partner', Credentials('123', 'other-pin'))
    assert re.fullmatch(r'card_[0-9a-f]{32}', cid)
    assert store.get_credentials('paloalto') == Credentials('00123', 'pin')
    assert store.get_card_credentials(cid) == Credentials('123', 'other-pin')
    with store.connection() as con:
        assert con.execute('SELECT credentials FROM accounts WHERE library_id=?', ('paloalto',)).fetchone()[0] == before['accounts'][0][1]
    with pytest.raises(ValueError, match='^Card number is already registered for this library$'):
        store.add_card('paloalto', 'Duplicate', Credentials('123', 'different-pin'))
    with pytest.raises(ValueError, match='^Card number is already registered for this library$'):
        store.set_card_credentials('paloalto', Credentials('123', 'different-pin'))
    store.add_card('sjpl', 'Other library', Credentials('123', 'different-pin'))
    for index in range(18):
        store.add_card('paloalto', f'Card {index}', Credentials(f'number-{index}', 'pin'))
    with pytest.raises(ValueError, match='limit'):
        store.add_card('paloalto', 'Too many', Credentials('overflow', 'pin'))


def test_metadata_only_mutations_noop_credentials_and_archive_isolation(store):
    store.set_credentials('paloalto', Credentials('11112222', 'pin'))
    other = store.add_card('paloalto', 'Partner', Credentials('33334444', 'pin'))
    store.save_snapshot('paloalto', snapshot('Default'))
    store.save_card_snapshot(other, snapshot('Partner'))
    before = raw(store)
    store.update_card(other, 'Renamed', False)
    assert raw(store) == before
    assert [i['title'] for i in store.items()] == ['Default']
    assert len(store.read_snapshot(include_disabled=True)['items']) == 2
    store.set_card_credentials(other, Credentials('33334444', 'pin'))
    assert raw(store) == before
    store.update_card(other, 'Renamed', True)
    store.set_card_credentials(other, Credentials('55556666', 'new-pin'))
    with store.connection() as con:
        archive = con.execute('SELECT * FROM card_snapshot_archive').fetchall()
        archived_items = con.execute('SELECT ordinal,deadline,data FROM card_snapshot_archive_items').fetchall()
        assert len(archive) == 1 and archive[0]['card_id'] == other
        original = next(row for row in before['items'] if row[0] == other)
        assert tuple(archived_items[0]) == original[1:]
        assert archive[0]['last_success'] == next(row for row in before['library_state'] if row[0] == other)[2]
        with pytest.raises(sqlite3.IntegrityError):
            con.execute('DELETE FROM card_snapshot_archive')
    assert [i['title'] for i in store.items()] == ['Default']
    assert store.get_credentials('paloalto') == Credentials('11112222', 'pin')


def test_membership_validation_pause_management_and_one_lock(store):
    from hub.store import UnknownCard
    cid = store.add_card('paloalto', 'Partner', Credentials('12345678', 'pin'))
    for invalid in ('missing', 'card_' + 'a' * 31, 'card_' + 'A' * 32, 'card_' + 'f' * 32, [], None):
        for operation in (lambda: store.get_card_credentials(invalid),
                          lambda: store.update_card(invalid, 'Name', True),
                          lambda: store.set_card_credentials(invalid, Credentials('x', 'y')),
                          lambda: store.save_card_snapshot(invalid, snapshot())):
            with pytest.raises(UnknownCard, match='^Unsupported card identifier$'):
                operation()
    with sync_lock(store):
        for operation in (lambda: store.add_card('sjpl', 'Other', Credentials('x', 'y')),
                          lambda: store.update_card(cid, 'Other', False),
                          lambda: store.set_card_credentials(cid, Credentials('x', 'y'))):
            with pytest.raises(SyncBusy):
                operation()
    store.update_card(cid, 'Partner', False)
    assert cid not in {c['card_id'] for c in store.cards()}
    assert store.get_card_credentials(cid) == Credentials('12345678', 'pin')
    with pytest.raises(UnknownCard):
        store.save_card_snapshot(cid, snapshot())
    with pytest.raises(UnknownCard):
        SyncService(store, lambda *_: pytest.fail('No network')).sync(card_id=cid)
    store.update_card(cid, 'Partner', True)
    with pytest.raises(UnknownCard):
        SyncService(store).sync('sjpl', card_id=cid)
    store.update_library('paloalto', 'Paused library', False)
    with pytest.raises(UnknownCard):
        store.save_card_snapshot(cid, snapshot())
    assert store.get_card_credentials(cid).card_number == '12345678'
    managed = store.card_management()
    card = next(c for c in managed['cards'] if c['card_id'] == cid)
    assert card['masked_number'] == '****5678'
    assert not card['library_enabled']
    assert 'pin' not in json.dumps(managed) and '12345678' not in json.dumps(managed)


def test_sync_isolation_actual_library_routing_aggregation_and_no_placeholder_network(store):
    cid = store.add_card('paloalto', 'Partner', Credentials('partner-number', 'partner-pin'))
    calls = []
    def fetch(library, credentials):
        calls.append((library, credentials.card_number))
        if credentials.card_number == 'broken-number':
            raise RuntimeError('sensitive-card sensitive-pin response body')
        return snapshot(credentials.card_number)
    service = SyncService(store, fetch)
    assert service.sync('paloalto')['paloalto']['ok']
    assert calls == [('paloalto', 'partner-number')]
    assert store.status()[0]['last_success']
    store.set_credentials('paloalto', Credentials('broken-number', 'broken-pin'))
    state = store.status()[0]
    assert state['last_success'] and state['stale'] and state['error_code']
    report = service.sync('paloalto')
    assert not report['paloalto']['ok']
    assert report['paloalto']['cards'][cid]['ok']
    assert 'sensitive' not in json.dumps(report)
    assert [i['title'] for i in store.items()] == ['partner-number']
    cards = {c['card_id']:c for c in store.cards('paloalto')}
    assert cards['paloalto']['error_code'] == 'SyncFailed'
    assert cards[cid]['error_code'] is None
    assert store.status()[0]['last_success']
    calls.clear()
    assert service.sync('sjpl')['sjpl']['error_code'] == 'NotConfigured'
    assert calls == []


def test_failed_card_retains_only_own_items_and_healthy_card_updates(store):
    store.set_credentials('paloalto', Credentials('default-number', 'pin'))
    cid = store.add_card('paloalto', 'Partner', Credentials('partner-number', 'pin'))
    store.save_snapshot('paloalto', snapshot('Old default'))
    store.save_card_snapshot(cid, snapshot('Old partner'))
    def fetch(library, credentials):
        if credentials.card_number == 'default-number':
            raise RuntimeError('private upstream error')
        return snapshot('New partner')
    assert not SyncService(store, fetch).sync('paloalto')['paloalto']['ok']
    assert {i['title'] for i in store.items()} == {'Old default', 'New partner'}


def test_snapshot_and_management_each_have_one_coherent_transaction_no_secret_metadata(store, monkeypatch):
    store.set_credentials('paloalto', Credentials('123456789', 'private-pin'))
    cid = store.add_card('paloalto', 'Partner', Credentials('123', 'private-pin'))
    store.save_snapshot('paloalto', snapshot())
    store.save_card_snapshot(cid, snapshot())
    original = store.connection
    statements = []
    @contextmanager
    def traced():
        with original() as con:
            con.set_trace_callback(statements.append)
            yield con
    store.connection = traced
    for operation in (store.read_snapshot, store.card_management):
        statements.clear()
        result = operation()
        assert statements[0] == 'BEGIN' and statements[-1] == 'COMMIT'
        assert statements.count('BEGIN') == 1
        assert not any(s.startswith(('INSERT', 'UPDATE', 'DELETE')) for s in statements)
    assert next(c for c in result['cards'] if c['card_id'] == cid)['masked_number'] == '***'
    monkeypatch.setattr(store.cipher, 'decrypt', lambda *_: pytest.fail('Snapshot metadata must not decrypt'))
    saved = store.read_snapshot()
    assert {i['card_id'] for i in saved['items']} == {'paloalto', cid}
    assert all(i['item_id'] == 'same-provider-id' and i['format'] == 'DVD' and i['due_date'] == '2026-11-13' for i in saved['items'])
    assert {'card_id', 'card_label', 'library_id', 'library_name'} <= saved['items'][0].keys()
    assert 'private-pin' not in json.dumps(store.cards())
    assert all(not {'credentials', 'account_key', 'card_number', 'pin'} & c.keys() for c in saved['cards'])


def test_actual_export_to_reminders_two_identical_provider_ids_default_fingerprint_compat(store, monkeypatch):
    store.set_credentials('paloalto', Credentials('first-private-number', 'private-pin'))
    store.save_snapshot('paloalto', snapshot())
    instant = datetime(2026, 11, 12, 17, tzinfo=timezone.utc)
    monkeypatch.setattr('hub.store.time.time', lambda: instant.timestamp())
    with store.connection() as con:
        con.execute('UPDATE library_state SET last_success=? WHERE library_id=?', (instant.isoformat(), 'paloalto'))
    first_export = export_snapshot(store)
    first = plan_export_reminders(first_export, instant)
    legacy = json.loads(json.dumps(first_export))
    for item in legacy['items']:
        item.pop('card_id', None)
        item.pop('card_label', None)
    assert plan_export_reminders(legacy, instant)['fingerprints'] == first['fingerprints']
    cid = store.add_card('paloalto', 'Partner', Credentials('second-private-number', 'private-pin'))
    store.save_card_snapshot(cid, snapshot())
    with store.connection() as con:
        con.execute('UPDATE library_state SET last_success=? WHERE library_id=?', (instant.isoformat(), cid))
    result = export_snapshot(Store.open_readonly(store.directory))
    assert len(result['items']) == 2 and result['schema_version'] == 1
    assert {i['card_id'] for i in result['items']} == {'paloalto', cid}
    serialized = json.dumps(result)
    for forbidden in ('private-number', 'private-pin', 'masked_number', 'account_key', 'credentials'):
        assert forbidden not in serialized
    planned = plan_export_reminders(result, instant)
    assert len(planned['fingerprints']) == 2
    assert planned['text'].count('Shared title') == 2
    assert 'Partner' in planned['text'] and 'My card' in planned['text']
    remaining = plan_export_reminders(result, instant, first['fingerprints'])
    assert len(remaining['fingerprints']) == 1 and 'Partner' in remaining['text']


def test_crud_and_worker_lock_exactly_once(store, monkeypatch):
    from hub import sync
    original = sync.sync_lock
    entries = []
    @contextmanager
    def counted(target):
        entries.append(True)
        with original(target):
            yield
    monkeypatch.setattr(sync, 'sync_lock', counted)
    operations = [
        lambda: store.set_credentials('paloalto', Credentials('default-number', 'pin')),
        lambda: store.add_card('paloalto', 'Partner', Credentials('partner-number', 'pin')),
    ]
    for operation in operations:
        entries.clear()
        operation()
        assert entries == [True]
    cid = next(c['card_id'] for c in store.cards('paloalto') if not c['is_default'])
    for operation in (
        lambda: store.update_card(cid, 'Renamed', True),
        lambda: store.set_card_credentials(cid, Credentials('partner-number', 'changed-pin')),
        lambda: SyncService(store, lambda *_: snapshot()).sync('paloalto'),
        lambda: SyncService(store, lambda *_: snapshot()).sync(card_id=cid),
    ):
        entries.clear()
        operation()
        assert entries == [True]


def test_atomic_add_library_card_and_snapshot_archive_failures(store):
    with store.connection() as con:
        con.execute("""CREATE TRIGGER reject_new_card BEFORE INSERT ON accounts
            WHEN NEW.library_id LIKE 'card_%' BEGIN SELECT RAISE(ABORT,'synthetic test'); END""")
    before = raw(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.add_card('paloalto', 'Partner', Credentials('new-number', 'pin'))
    assert len(store.cards(include_disabled=True)) == 3 and raw(store) == before
    with store.connection() as con:
        con.execute('DROP TRIGGER reject_new_card')
        con.execute("""CREATE TRIGGER reject_library_mapping BEFORE INSERT ON library_cards
            WHEN NEW.library_id='atomic' BEGIN SELECT RAISE(ABORT,'synthetic test'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.add_library('Atomic', 'https://atomic.bibliocommons.com')
    assert 'atomic' not in store.libraries() and raw(store) == before
    store.set_credentials('paloalto', Credentials('old-number', 'old-pin'))
    store.save_snapshot('paloalto', snapshot())
    before = raw(store)
    with store.connection() as con:
        con.execute("""CREATE TRIGGER reject_archive BEFORE INSERT ON card_snapshot_archive_items
            BEGIN SELECT RAISE(ABORT,'synthetic test'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        store.set_credentials('paloalto', Credentials('new-number', 'new-pin'))
    assert raw(store) == before
    with store.connection() as con:
        assert con.execute('SELECT COUNT(*) FROM card_snapshot_archive').fetchone()[0] == 0
    assert store.get_credentials('paloalto') == Credentials('old-number', 'old-pin')


def test_partial_index_and_total_cap_include_paused_cards(store):
    with store.connection() as con:
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO library_cards VALUES ('card_00000000000000000000000000000000','paloalto','distinct','Impossible',1,1)")
    # Populate a bounded synthetic registry without invoking any connector.
    for index in range(97):
        store.add_library(f'Library {index}', f'https://limit-{index}.bibliocommons.com')
    store.update_card('paloalto', 'Paused', False)
    assert len(store.cards(include_disabled=True)) == 100
    with pytest.raises(ValueError, match='limit'):
        store.add_card('sjpl', 'Over cap', Credentials('new-number', 'pin'))
    with pytest.raises(ValueError, match='limit'):
        store.add_library('Over cap', 'https://overflow.bibliocommons.com')
    assert len(store.cards(include_disabled=True)) == 100


@pytest.mark.parametrize('label', [None, '', ' ', 3, 'x' * 121, 'bad\nlabel', '\u202e'])
def test_invalid_labels_are_non_destructive(store, label):
    before = raw(store)
    for operation in (
        lambda: store.add_card('paloalto', label, Credentials('number', 'pin')),
        lambda: store.update_card('paloalto', label, True),
    ):
        with pytest.raises(ValueError, match='^Invalid card label$'):
            operation()
    assert raw(store) == before
    assert len(store.cards(include_disabled=True)) == 3


@pytest.mark.parametrize('credentials', [None, {}, Credentials('', 'pin'), Credentials('number', ''),
                                        Credentials(1234, 'pin'), Credentials('x' * 1025, 'pin')])
def test_invalid_credentials_and_unknown_membership_are_safe(store, credentials):
    from hub.store import UnknownCard
    before = raw(store)
    for operation in (
        lambda: store.add_card('paloalto', 'Name', credentials),
        lambda: store.set_card_credentials('paloalto', credentials),
    ):
        with pytest.raises(ValueError, match='^Both credential fields must be nonempty and at most 1024 characters$'):
            operation()
    with pytest.raises(UnknownCard, match='^Unsupported card identifier$'):
        store.set_card_credentials('private-input-do-not-echo', credentials)
    assert raw(store) == before


def test_paused_default_never_fetches_or_changes_state_and_no_active_slots_unverified(store):
    store.set_credentials('paloalto', Credentials('default-number', 'pin'))
    store.save_snapshot('paloalto', snapshot('Default'))
    cid = store.add_card('paloalto', 'Partner', Credentials('partner-number', 'pin'))
    store.save_card_snapshot(cid, snapshot('Partner'))
    store.update_card('paloalto', 'My card', False)
    before = raw(store)
    calls = []
    service = SyncService(store, lambda lid, creds: calls.append((lid, creds.card_number)) or Snapshot(()))
    assert service.sync('paloalto')['paloalto']['ok']
    assert calls == [('paloalto', 'partner-number')]
    after = raw(store)
    for table in before:
        assert [r for r in before[table] if r[0] == 'paloalto'] == [r for r in after[table] if r[0] == 'paloalto']
    store.update_card(cid, 'Partner', False)
    before = raw(store)
    calls.clear()
    assert service.sync('paloalto') == {'paloalto':{'ok':False, 'error_code':'NotConfigured',
                                                'error':'Account not connected. Use the local setup command.'}}
    assert calls == [] and raw(store) == before
    state = store.status()[0]
    assert not state['connected'] and state['stale'] and state['last_success'] is None
    assert store.items() == []
    assert export_snapshot(store)['items'] == []
    assert len(store.card_management()['cards']) == 4


def test_real_provider_dispatch_two_cards_same_bc_or_vega_library(store, monkeypatch):
    from hub import bibliocommons, vega
    mv = store.add_library('Mountain View', 'https://librarycatalog.mountainview.gov')
    default = Credentials('mv-default-number', 'mv-default-pin')
    partner = Credentials('mv-partner-number', 'mv-partner-pin')
    store.set_credentials(mv, default)
    extra = store.add_card(mv, 'Partner', partner)
    calls = []
    def vega_fetch(number, pin, *, catalog_url):
        calls.append((number, pin, catalog_url))
        return Snapshot((LibraryItem('loan', 'Physical DVD', 'out', item_id='same-id',
                                    format='DVD', due_date=date(2026, 11, 13), source_url=catalog_url),))
    monkeypatch.setattr(vega, 'fetch', vega_fetch)
    assert SyncService(store).sync(mv)[mv]['ok']
    assert set(calls) == {(default.card_number, default.pin, 'https://librarycatalog.mountainview.gov'),
                          (partner.card_number, partner.pin, 'https://librarycatalog.mountainview.gov')}
    exported = export_snapshot(store)
    assert {i['card_id'] for i in exported['items']} == {mv, extra}
    assert all(i['format'] == 'DVD' and i['item_id'] == 'same-id' and i['due_date'] == '2026-11-13'
               and i['source_url'] == 'https://librarycatalog.mountainview.gov' for i in exported['items'])
    store.set_credentials('paloalto', Credentials('bc-default-number', 'pin'))
    bc_extra = store.add_card('paloalto', 'Partner', Credentials('bc-partner-number', 'pin'))
    calls.clear()
    def bc_fetch(lid, number, pin):
        calls.append((lid, number, pin))
        return {'loans':[], 'holds':[]}
    monkeypatch.setattr(bibliocommons, 'fetch', bc_fetch)
    assert SyncService(store).sync('paloalto')['paloalto']['ok']
    assert {c[:2] for c in calls} == {('paloalto', 'bc-default-number'), ('paloalto', 'bc-partner-number')}
    assert {c['card_id'] for c in store.cards('paloalto', include_unconfigured=False)} == {'paloalto', bc_extra}


def test_hold_fingerprints_separate_cards_preserve_default_and_escape_owner(store, monkeypatch):
    instant = datetime(2026, 11, 12, 17, tzinfo=timezone.utc)
    monkeypatch.setattr('hub.store.time.time', lambda: instant.timestamp())
    holds = Snapshot((LibraryItem('hold', 'Shared hold', 'Ready for pickup', item_id='same-hold-id',
                                  pickup_deadline=date(2026, 11, 13), pickup_location='Main'),))
    store.set_credentials('paloalto', Credentials('first-number', 'pin'))
    store.save_snapshot('paloalto', holds)
    cid = store.add_card('paloalto', '<b>Partner</b> @everyone', Credentials('second-number', 'pin'))
    store.save_card_snapshot(cid, holds)
    with store.connection() as con:
        con.execute('UPDATE library_state SET last_success=?', (instant.isoformat(),))
    exported = export_snapshot(store)
    result = plan_export_reminders(exported, instant)
    assert len(result['fingerprints']) == 4
    assert result['text'].count('Shared hold') == 2
    assert '<b>' not in result['text'] and '@everyone' not in result['text']
    legacy = json.loads(json.dumps(exported))
    legacy['items'] = [item for item in legacy['items'] if item['card_id'] == 'paloalto']
    for item in legacy['items']:
        item.pop('card_id')
        item.pop('card_label')
    old = plan_export_reminders(legacy, instant)
    assert len(old['fingerprints']) == 2
    remaining = plan_export_reminders(exported, instant, old['fingerprints'])
    assert len(remaining['fingerprints']) == 2 and 'Partner' in remaining['text']
    assert 'My card' not in remaining['text']


@pytest.mark.parametrize('target_default', [True, False])
def test_explicit_switch_archives_exact_target_state_and_preserves_sibling_bytes(store, target_default):
    store.set_credentials('paloalto', Credentials('default-number', 'default-pin'))
    cid = store.add_card('paloalto', 'Partner', Credentials('partner-number', 'partner-pin'))
    store.save_snapshot('paloalto', snapshot('Default'))
    store.save_card_snapshot(cid, snapshot('Partner'))
    target, sibling = ('paloalto', cid) if target_default else (cid, 'paloalto')
    store.record_card_attempt(target)
    store.record_card_failure(target, 'ConnectorUnavailable', 'Retained test state')
    before = raw(store)
    store.set_card_credentials(target, Credentials('replacement-number', 'replacement-pin'))
    after = raw(store)
    for table in before:
        assert [r for r in after[table] if r[0] == sibling] == [r for r in before[table] if r[0] == sibling]
    assert not [r for r in after['items'] if r[0] == target]
    with store.connection() as con:
        archived = con.execute('SELECT * FROM card_snapshot_archive').fetchone()
        assert archived['card_id'] == target
        assert tuple(archived)[3:] == next(r for r in before['library_state'] if r[0] == target)[1:]
        assert [tuple(r) for r in con.execute('SELECT ordinal,deadline,data FROM card_snapshot_archive_items')] == [
            r[1:] for r in before['items'] if r[0] == target]
    assert store.status()[0]['last_success'] is not None
    assert store.status()[0]['stale']


def test_pause_duplicate_and_coherent_export_identity_use_current_map_only(store, monkeypatch):
    store.set_credentials('paloalto', Credentials('default-number', 'pin'))
    cid = store.add_card('paloalto', 'Partner', Credentials('partner-number', 'pin'))
    store.save_card_snapshot(cid, snapshot())
    store.update_card(cid, 'Partner', False)
    with pytest.raises(ValueError, match='^Card number is already registered for this library$'):
        store.add_card('paloalto', 'Duplicate paused', Credentials('partner-number', 'new-pin'))
    store.update_card(cid, 'Renamed partner', True)
    with store.connection() as con:
        row = con.execute('SELECT data FROM items WHERE library_id=?', (cid,)).fetchone()
        value = json.loads(row['data'])
        value.update(card_id='fake-card', card_label='fake-label', masked_number='forbidden-mask',
                     card_number='forbidden-number', pin='forbidden-pin')
        con.execute('UPDATE items SET data=? WHERE library_id=?', (json.dumps(value), cid))
    monkeypatch.setattr(store, 'cards', lambda *_: pytest.fail('Export must use the coherent read, not fresh metadata'))
    monkeypatch.setattr(store.cipher, 'decrypt', lambda *_: pytest.fail('Export must never decrypt'))
    exported = export_snapshot(store)
    assert exported['items'][0]['card_id'] == cid
    assert exported['items'][0]['card_label'] == 'Renamed partner'
    for forbidden in ('fake-card', 'fake-label', 'forbidden-mask', 'forbidden-number', 'forbidden-pin'):
        assert forbidden not in json.dumps(exported)


def test_historical_missing_scope_defaults_only_on_display_without_raw_rewrite(store):
    store.set_credentials('paloalto', Credentials('default-number', 'pin'))
    store.save_snapshot('paloalto', snapshot())
    with store.connection() as con:
        row = con.execute("SELECT data FROM items WHERE library_id='paloalto'").fetchone()
        value = json.loads(row['data'])
        value.pop('material_scope', None)
        historical_raw = json.dumps(value, ensure_ascii=False, indent=2)
        con.execute("UPDATE items SET data=? WHERE library_id='paloalto'", (historical_raw,))
    before = raw(store)
    assert store.read_snapshot()['items'][0]['material_scope'] == 'physical'
    assert export_snapshot(store)['items'][0]['material_scope'] == 'physical'
    assert raw(store) == before


@pytest.mark.parametrize('invalid_scope', [None, '', 'digital', 'Physical', [], 1])
def test_invalid_material_scope_rejected_at_display_export_and_reminder_boundary(store, invalid_scope):
    store.set_credentials('paloalto', Credentials('default-number', 'pin'))
    store.save_snapshot('paloalto', snapshot())
    exported = export_snapshot(store)
    exported['items'][0]['material_scope'] = invalid_scope
    with pytest.raises(ValueError, match='^Invalid reminder snapshot$'):
        plan_export_reminders(exported, datetime(2026, 11, 12, 17, tzinfo=timezone.utc))
    with store.connection() as con:
        row = con.execute("SELECT data FROM items WHERE library_id='paloalto'").fetchone()
        value = json.loads(row['data'])
        value['material_scope'] = invalid_scope
        con.execute("UPDATE items SET data=? WHERE library_id='paloalto'", (json.dumps(value),))
    with pytest.raises(ValueError, match='^Invalid saved material scope$'):
        store.read_snapshot()
    with pytest.raises(ValueError, match='^Invalid saved material scope$'):
        export_snapshot(store)


def test_actual_export_excludes_unclassified_loan_hold_alerts_and_retains_safe_warning(store, monkeypatch):
    instant = datetime(2026, 11, 12, 17, tzinfo=timezone.utc)
    monkeypatch.setattr('hub.store.time.time', lambda: instant.timestamp())
    store.set_credentials('paloalto', Credentials('default-number', 'pin'))
    response = Snapshot((
        LibraryItem('loan', 'Known physical book', 'out', due_date=date(2026, 11, 13), item_id='physical-id'),
        LibraryItem('loan', 'Unclassified loan do not alert', 'out', due_date=date(2026, 11, 13),
                    item_id='unknown-loan', material_scope='unclassified'),
        LibraryItem('hold', 'Unclassified hold do not alert', 'Ready for pickup', pickup_deadline=date(2026, 11, 13),
                    item_id='unknown-hold', material_scope='unclassified'),
    ))
    assert SyncService(store, lambda *_: response).sync('paloalto')['paloalto']['ok']
    with store.connection() as con:
        con.execute('UPDATE library_state SET last_success=?', (instant.isoformat(),))
    exported = export_snapshot(store)
    assert [item['material_scope'] for item in exported['items']].count('unclassified') == 2
    result = plan_export_reminders(exported, instant)
    physical_only = json.loads(json.dumps(exported))
    physical_only['items'] = [item for item in physical_only['items'] if item['material_scope'] == 'physical']
    expected = plan_export_reminders(physical_only, instant)
    assert result['fingerprints'] == expected['fingerprints']
    assert len(result['fingerprints']) == 1
    assert 'Known physical book' in result['text']
    assert 'Unclassified loan do not alert' not in result['text']
    assert 'Unclassified hold do not alert' not in result['text']
    assert 'WARNING: Unclassified materials' in result['text']
    assert 'check your library account' in result['text']
    exported['items'] = [item for item in exported['items'] if item['material_scope'] == 'unclassified']
    only_unclassified = plan_export_reminders(exported, instant)
    assert only_unclassified['fingerprints'] == []
    assert 'WARNING: Unclassified materials' in only_unclassified['text']
    assert 'Ready for pickup' not in only_unclassified['text']
    assert 'due tomorrow' not in only_unclassified['text']
