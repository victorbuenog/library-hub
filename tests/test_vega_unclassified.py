"""User-approved scope fallback; all rows are synthetic or public enums."""
from dataclasses import asdict, fields, replace
import json
from pathlib import Path

import httpx
import pytest

from hub import vega
from hub.media import media_category
from hub.providers import LibraryItem, InvalidSnapshot, Snapshot, validate_snapshot
from test_vega import dictionaries, hold, loan, normalize, SyntheticFlow


@pytest.mark.parametrize('code', ['-', '7', 'article', 'v', 'synthetic-unknown'])
@pytest.mark.parametrize('vendor', ['gates', 'rapido', 'oaipmh', 'synthetic-vendor'])
def test_unreviewed_material_and_vendor_are_other_not_inferred_from_title(code, vendor):
    row = loan()
    row['vendor'] = vendor
    row['resource'].update(materialType=code, title='Synthetic DVD book audiobook')
    item, = normalize([row], []).items
    assert item.title == row['resource']['title']
    assert item.material_scope == 'unclassified'
    assert item.format == 'Unclassified'
    assert media_category(item.format) == 'other'
    assert asdict(item)['material_scope'] == 'unclassified'  # warning/reminder signal


@pytest.mark.parametrize('vendor', ['rapido', 'oaipmh', 'synthetic-vendor'])
def test_known_material_uncertain_vendor_is_not_physical(vendor):
    row = loan()
    row['vendor'] = vendor
    assert normalize([row], []).items[0].material_scope == 'unclassified'


@pytest.mark.parametrize('code', ['f', '1', 'synthetic-unknown'])
def test_missing_dictionary_code_retained_not_silently_excluded(code):
    d = dictionaries()
    row = loan()
    row['resource']['materialType'] = code
    material = [m for m in d['material-types'] if m['code'] != code]
    item, = vega.normalize_snapshot([row], [], material, d['locations']).items
    assert item.material_scope == 'unclassified'
    assert item.format == 'Unclassified'


def test_repeated_titles_remain_distinct_transactions():
    rows = [loan('synthetic-one'), loan('synthetic-two')]
    for row in rows:
        row['resource']['materialType'] = '-'
    result = normalize(rows, [])
    assert len(result.items) == 2
    assert result.items[0].title == result.items[1].title
    assert result.items[0].item_id != result.items[1].item_id


@pytest.mark.parametrize('vendor', ['gates', 'overdrive'])
def test_known_digital_still_excluded(vendor):
    row = loan()
    row['vendor'] = vendor
    row['resource']['materialType'] = '1'
    assert normalize([row], []).items == ()


def test_unclassified_waiting_hold_without_pickup_deadline():
    row = hold('0')
    del row['expirationDate']
    row['resource']['materialType'] = '-'
    item, = normalize([], [row]).items
    assert item.material_scope == 'unclassified'
    assert item.status == 'Waiting'
    assert item.pickup_deadline is None


@pytest.mark.parametrize('damage', ['status', 'due', 'title', 'partial', 'vendor', 'duplicate', 'ready-deadline'])
def test_scope_fallback_does_not_bypass_row_guards(damage):
    row = hold('i') if damage == 'ready-deadline' else loan()
    row['resource']['materialType'] = '-'
    if damage == 'status':
        row = hold('synthetic-unknown')
        row['resource']['materialType'] = '-'
    elif damage == 'due': row['dueDate'] = None
    elif damage == 'title': row['resource']['title'] = None
    elif damage == 'partial': row['partial'] = True
    elif damage == 'vendor': row['vendor'] = None
    elif damage == 'ready-deadline': del row['expirationDate']
    rows = [row, row] if damage == 'duplicate' else [row]
    with pytest.raises(vega.ConnectorError):
        normalize(rows if 'dueDate' in row else [], [] if 'dueDate' in row else rows)


@pytest.mark.parametrize('damage', ['duplicate', 'missing-field', 'bad-bool', 'known-signature-drift'])
def test_dictionary_guards_survive_unclassified_fallback(damage):
    d = dictionaries()
    if damage == 'duplicate': d['material-types'].append(d['material-types'][0])
    elif damage == 'missing-field': del d['material-types'][0]['workType']
    elif damage == 'bad-bool': d['material-types'][0]['chosen'] = None
    else:
        next(m for m in d['material-types'] if m['code'] == 'f')['formatGroup'] = 'eBook'
    row = loan()
    if damage != 'known-signature-drift': row['resource']['materialType'] = '-'
    with pytest.raises(vega.ConnectorError):
        vega.normalize_snapshot([row], [], d['material-types'], d['locations'])


@pytest.mark.parametrize('code', ['f', '1'])
def test_known_contradictions_not_hidden(code):
    row = hold('i') if code == '1' else loan()
    row['resource']['materialType'] = code
    row['vendor'] = 'overdrive'
    with pytest.raises(vega.ConnectorError):
        normalize([] if code == '1' else [row], [row] if code == '1' else [])


def test_unclassified_full_authenticated_transport_boundary():
    flow = SyntheticFlow()
    def handler(request):
        response = flow(request)
        if request.url.path == vega.HOLDS:
            row = hold('0')
            row['resource']['materialType'] = '-'
            return httpx.Response(200, json=[row])
        return response
    result = vega.fetch('synthetic-card', 'synthetic-pin', transport=httpx.MockTransport(handler))
    validate_snapshot(result)
    assert [item.material_scope for item in result.items] == ['physical', 'unclassified']
    assert len([r for r in flow.requests if r.method == 'POST' and r.url.host == 'classiccatalog.mountainview.gov']) == 1


def test_optional_scope_preserves_default_callers_and_serialization():
    item = LibraryItem('loan', 'Synthetic title', 'Checked Out')
    scope_field = next(field for field in fields(LibraryItem) if field.name == 'material_scope')
    assert scope_field.default == 'physical'
    assert item.material_scope == 'physical'
    assert item.cover_source is None
    validate_snapshot(Snapshot((item,)))
    assert asdict(item)['material_scope'] == 'physical'

    legacy = LibraryItem('loan', 'Synthetic title', 'Checked Out', None, None,
                         'synthetic-id', 'Synthetic author', 'Main', 2, 'Book', None)
    assert (legacy.item_id, legacy.author, legacy.pickup_location, legacy.queue_position,
            legacy.format, legacy.source_url) == ('synthetic-id', 'Synthetic author', 'Main', 2, 'Book', None)
    assert legacy.material_scope == 'physical'
    assert legacy.cover_source is None
    explicit_scope = LibraryItem('loan', 'Synthetic title', 'Checked Out', None, None,
                                 None, None, None, None, None, None, 'unclassified')
    assert explicit_scope.material_scope == 'unclassified'
    assert explicit_scope.cover_source is None


def test_sanitized_observed_waiting_hold_reconstruction_offline():
    """Public enums/type/date-pattern only; no actual patron values are retained."""
    fixture = json.loads((Path(__file__).parents[1] /
        'research/mountainview-acceptance/synthetic-reconstruction.json').read_text())
    assert fixture['synthetic'] is True
    item, = normalize(fixture['loans'], fixture['holds']).items
    assert item.material_scope == 'unclassified'
    assert item.format == 'Unclassified'
    assert media_category(item.format) == 'other'
    assert item.status == 'Waiting'
    assert item.due_date is None and item.pickup_deadline is None
    assert 'expirationDate' not in fixture['holds'][0]
    assert fixture['holds'][0]['neededBy'].startswith('2028-')


@pytest.mark.parametrize('value', [None, '', 'digital', 'Physical', [], 1])
def test_invalid_material_scope_rejected(value):
    item = replace(LibraryItem('loan', 'Synthetic title', 'Checked Out'), material_scope=value)
    with pytest.raises(InvalidSnapshot):
        validate_snapshot(Snapshot((item,)))
