"""Adapter tests use the documented sanitized CLI export shape."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.reminders import plan_export_reminders

LA = ZoneInfo('America/Los_Angeles')
NOW = datetime(2026, 11, 12, 9, tzinfo=LA)


def export(*, connected=True, last_success=None, stale=False, error=None, items=None):
    return {
        'schema_version': 1, 'exported_at': NOW.astimezone(ZoneInfo('UTC')).isoformat(),
        'libraries': [
            {'library_id': 'paloalto', 'name': 'Palo Alto City Library', 'connected': connected,
             'last_attempt': None, 'last_success': last_success or NOW.isoformat(),
             'stale': stale, 'error_code': 'SyncFailed' if error else None, 'error': error},
            {'library_id': 'sjpl', 'name': 'San José Public Library', 'connected': False,
             'last_attempt': None, 'last_success': None, 'stale': True,
             'error_code': 'NotConfigured', 'error': 'Not configured'},
            {'library_id': 'sunnyvale', 'name': 'Sunnyvale Public Library', 'connected': False,
             'last_attempt': None, 'last_success': None, 'stale': True,
             'error_code': 'NotConfigured', 'error': 'Not configured'},
        ], 'items': items or [],
    }


def item(kind='loan', **kw):
    base = {'library_id': 'paloalto', 'library_name': 'Palo Alto City Library',
            'kind': kind, 'title': 'Synthetic book', 'status': 'Checked out',
            'due_date': '2026-11-13' if kind == 'loan' else None,
            'pickup_deadline': None if kind == 'loan' else '2026-11-13',
            'item_id': 'copy-1', 'author': None, 'pickup_location': 'Main',
            'queue_position': None, 'format': 'BOOK', 'source_url': None}
    base.update(kw)
    return base


def test_real_export_flat_items_are_grouped_and_source_library_is_attributed():
    data = export(items=[item(), item('hold', item_id='hold-1', status='Ready for pickup')])
    result = plan_export_reminders(data, NOW)
    assert 'Palo Alto City Library' in result['text']
    assert 'Synthetic book' in result['text']
    assert 'due tomorrow' in result['text']
    assert 'Ready for pickup' in result['text']
    assert len(result['fingerprints']) == 3


def test_unconnected_and_empty_exports_are_silent_not_all_clear():
    assert plan_export_reminders(export(), NOW) == {'text': '', 'fingerprints': []}
    data = export(connected=False, items=[item()])
    assert plan_export_reminders(data, NOW) == {'text': '', 'fingerprints': []}


def test_two_hour_freshness_boundary_and_stale_cached_item():
    at_boundary = NOW - timedelta(hours=2)
    result = plan_export_reminders(export(last_success=at_boundary.isoformat(), items=[item()]), NOW)
    assert 'STALE' not in result['text']
    stale = NOW - timedelta(hours=2, seconds=1)
    result = plan_export_reminders(export(last_success=stale.isoformat(), items=[item()]), NOW)
    assert 'STALE' in result['text'] and 'due tomorrow' in result['text']


def test_export_stale_flag_and_error_are_preserved():
    result = plan_export_reminders(export(stale=True, error='safe error', items=[item()]), NOW)
    assert 'STALE' in result['text'] and 'due tomorrow' in result['text']
    assert 'safe error' not in result['text']


@pytest.mark.parametrize('mutate', [
    lambda data: data.update(schema_version=True),
    lambda data: data['items'].append(item(library_id='unknown')),
    lambda data: data['items'].append(item(kind='other')),
    lambda data: data['libraries'][0].update(connected='true'),
])
def test_malformed_export_fails_closed(mutate):
    data = export(items=[item()])
    mutate(data)
    with pytest.raises(ValueError, match='^Invalid reminder snapshot$'):
        plan_export_reminders(data, NOW)
