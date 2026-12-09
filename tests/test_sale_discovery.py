from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import json
import stat
from threading import Barrier
from zoneinfo import ZoneInfo

import pytest

from hub import sale_discovery as discovery, sale_sources, sales


IDS = ('mountainview', 'paloalto', 'sccl', 'sjpl', 'sunnyvale')
NOW = datetime(2026, 12, 3, 21, tzinfo=ZoneInfo('America/Los_Angeles'))
LATER = datetime(2026, 12, 10, 7, tzinfo=NOW.tzinfo)
HOME = 'https://friends.example.org/sales/'
LIBRARY = 'sjpl'
FACEBOOK = 'https://www.facebook.com/FriendsSale'
INSTAGRAM = 'https://www.instagram.com/friends_sale/'
BLUESKY = 'https://bsky.app/profile/friends.example.org'
COVERAGE = {key: {'status': 'unavailable', 'sources': []} for key in IDS}
BASE = {'title': 'Friends’ Book Sale', 'source_url': 'https://calendar.example.org/events/1',
        'sessions': [{'date': '2026-12-17'}, {'date': '2026-12-18', 'start': '09:00', 'end': '10:00'}],
        'location': 'Public library', 'private': 'NOT PUBLIC', 'card': 'DO NOT EXPORT'}


@pytest.fixture
def environment(tmp_path, monkeypatch):
    directory = tmp_path / 'data'
    directory.mkdir()
    manifest = {key: {'web_hosts': [f'{key}.example.org'], 'social_profiles': []} for key in IDS}
    manifest[LIBRARY] = {'web_hosts': ['friends.example.org', 'calendar.example.org'],
                         'social_profiles': [FACEBOOK, INSTAGRAM, BLUESKY,
                                             'https://facebook.com/profile.php?id=1234']}
    manifest_path = tmp_path / 'manifest.json'
    manifest_path.write_text(json.dumps(manifest))
    monkeypatch.setattr(discovery, 'SOURCES', manifest_path)
    listings = {LIBRARY: {'events': [deepcopy(BASE)], 'pin': 'PRIVATE PIN', 'source_url': HOME}}

    def public_only(folder, *, include_discovery):
        assert folder == directory
        assert include_discovery is False
        return listings

    monkeypatch.setattr(sale_sources, 'read_listings', public_only)
    return directory, listings


def candidate(*records, coverage=None):
    return {'version': 1, 'coverage': deepcopy(COVERAGE if coverage is None else coverage),
            'records': list(records)}


def new(**changes):
    return {'library_id': LIBRARY, 'title': 'Holiday Media Sale', 'source_kind': 'organizer',
            'source_url': HOME, 'sessions': [{'date': '2026-12-19'}], **changes}


def update(**changes):
    result = new(title=BASE['title'], match_key=discovery.match_key(LIBRARY, BASE), **changes)
    result.pop('sessions')
    return result


def test_context_is_public_and_matches_before_clipping(environment):
    directory, listings = environment
    event = listings[LIBRARY]['events'][0]
    event['sessions'] = [{'date': '2026-11-25', 'raw': 'PRIVATE'},
                         {'date': '2026-11-26', 'preview': True, 'raw': 'PRIVATE'},
                         {'date': '2027-02-11'}, {'date': '2027-02-12'}]
    listings[LIBRARY]['events'].append({**BASE, 'sessions': [{'date': '2027-02-12'}]})
    result = discovery.context(directory, now=NOW)
    assert result['today'] == '2026-12-03'
    assert result['earliest'] == '2026-11-26'
    assert result['active_until'] == '2027-02-03'
    assert result['until'] == '2027-02-11'
    row, = result['listings'][LIBRARY]['events']
    assert row['match_key'] == discovery.match_key(LIBRARY, event)
    assert row['sessions'] == [{'date': '2026-11-26', 'preview': True}, {'date': '2027-02-11'}]
    assert 'PRIVATE' not in json.dumps(result) and 'NOT PUBLIC' not in json.dumps(result)
    assert 'DO NOT EXPORT' not in json.dumps(result)


def test_key_normalizes_title_and_uses_first_announced_date():
    plain = {**BASE, 'title': 'Friends’ book sale'}
    equivalent = {**BASE, 'title': '  FRIENDS’  BOOK\tSALE ', 'sessions': list(reversed(BASE['sessions']))}
    key = discovery.match_key(LIBRARY, plain)
    assert len(key) == 20 and all(c in '0123456789abcdef' for c in key)
    assert key == discovery.match_key(LIBRARY, equivalent)
    assert key != discovery.match_key('sccl', plain)
    assert key != discovery.match_key(LIBRARY, {**plain, 'source_url': HOME})
    assert key != discovery.match_key(LIBRARY, {**plain, 'sessions': BASE['sessions'][1:]})


def test_anchored_los_altos_observation_accepts_an_adjacent_preview(tmp_path):
    # Exercise the real curated schedule and parent-owned reviewed manifest.
    current = NOW.replace(year=2027, month=1, day=30)
    rows = discovery.context(tmp_path, now=current)['listings']['sccl']['events']
    base = next(row for row in rows if row['title'] == 'Los Altos Library Friends Community Book Sale')
    assert base['sessions'][0]['date'] == '2027-02-06'
    preview = {'date': '2027-02-05', 'start': '17:00', 'end': '20:00',
               'label': 'Members’ preview', 'preview': True}
    submitted = new(library_id='sccl', title=base['title'], source_url=base['source_url'],
                    match_key=base['match_key'], sessions=[preview, *base['sessions']])
    coverage = deepcopy(COVERAGE)
    coverage['sccl'] = {'status': 'checked', 'sources': [{'url': base['source_url'], 'status': 'checked'}]}
    stored, = discovery.publish(tmp_path, candidate(submitted, coverage=coverage), now=current)['records']
    assert stored['match_key'] == base['match_key'] and stored['sessions'][0] == preview
    assert discovery.read_discovery(tmp_path)['records'] == [stored]
    listings = sale_sources.read_listings(tmp_path)
    display = sales.build_sales([{'library_id': 'sccl', 'name': 'County', 'enabled': True}], listings,
                                current.date(), now=current)
    rendered = next(row for row in display['events'] if row['title'] == base['title'])
    assert rendered['sessions'][0]['date'] == preview['date'] and rendered['sessions'][0]['preview'] is True


def test_publish_owner_private_and_retains_last_observation(environment):
    directory, _ = environment
    other_file = directory / 'hub.sqlite3'
    other_file.write_bytes(b'unrelated')
    published = discovery.publish(directory, candidate(new(prices='$1'), update(video=True)), now=NOW)
    assert published == discovery.read_discovery(directory)
    assert set(published) == {'version', 'checked_at', 'coverage', 'records'}
    assert all(row['observed_at'] == NOW.isoformat() for row in published['records'])
    path = directory / 'public-sales' / 'discovery.json'
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert list(path.parent.iterdir()) == [path]
    assert other_file.read_bytes() == b'unrelated'
    coverage = {key: {'status': 'checked', 'sources': []} for key in IDS}
    next_run = discovery.publish(directory, candidate(coverage=coverage), now=LATER)
    assert next_run['checked_at'] == LATER.isoformat()
    assert next_run['coverage'] == coverage
    assert next_run['records'] == published['records']


def test_exact_updates_cancellation_and_expiry(environment):
    directory, _ = environment
    first = discovery.publish(directory, candidate(new(prices='$1'), update(video=True)), now=NOW)
    first_new = next(row for row in first['records'] if 'match_key' not in row)
    key = discovery.match_key(LIBRARY, first_new)
    result = discovery.publish(directory, candidate(
        new(match_key=key, location='Library entrance'), update(cancelled=True)), now=LATER)
    actual_new = next(row for row in result['records'] if 'match_key' not in row)
    assert actual_new['location'] == 'Library entrance' and actual_new['prices'] == '$1'
    record = next(row for row in result['records'] if 'match_key' in row)
    assert record['cancelled'] is True and record['match_key'] == discovery.match_key(LIBRARY, BASE)
    assert all(row['observed_at'] == LATER.isoformat() for row in result['records'])
    assert [event['match_key'] for event in discovery.context(directory, now=LATER)['listings'][LIBRARY]['events']] == [
        discovery.match_key(LIBRARY, BASE), key]
    jan_1 = datetime(2027, 1, 1, tzinfo=NOW.tzinfo)
    assert discovery.publish(directory, candidate(), now=jan_1)['records'] == []


def test_multiple_sources_for_the_same_sale_keep_their_own_facts_and_age(environment):
    directory, _ = environment
    organizer = update(prices='$1 DVDs')
    another = update(source_url='https://calendar.example.org/events/1', notes='Cash accepted')
    discovery.publish(directory, candidate(organizer, another), now=NOW)
    later = discovery.publish(directory, candidate({**another, 'notes':'Card accepted'}), now=LATER)
    a, b = later['records']
    assert a['source_url'] == HOME and a['prices'] == '$1 DVDs' and a['observed_at'] == NOW.isoformat()
    assert b['source_url'] == another['source_url'] and b['notes'] == 'Card accepted'
    assert 'prices' not in b and b['observed_at'] == LATER.isoformat()


@pytest.mark.parametrize('change', [
    {'x': 'unsupported'}, {'title': '   '}, {'title': 'x' * 1000}, {'video': 1},
    {'notes': None}, {'location': 'bad\u202e text'}, {'observed_at': NOW.isoformat()},
    {'cancelled': True}, {'cancelled': False}, {'match_key': 'f' * 20},
    {'library_id': 'unknown'}, {'profile_url': FACEBOOK}, {'sessions': []},
    {'sessions': [{'date': '20261219'}]}, {'sessions': [{'date': '2026-02-31'}]},
    {'sessions': [{'date': '2026-11-25'}]}, {'sessions': [{'date': '2027-02-12'}]},
    {'sessions': [{'date': '2026-12-19', 'start': '9:00', 'end': '12:00'}]},
    {'sessions': [{'date': '2026-12-19', 'start': '09:00'}]},
    {'sessions': [{'date': '2026-12-19', 'start': '23:00', 'end': '03:00'}]},
    {'sessions': [{'date': '2026-12-19', 'start': '10:00', 'end': '10:00'}]},
    {'sessions': [{'date': '2026-12-19', 'preview': 'true'}]},
    {'sessions': [{'date': '2026-12-19'}, {'date': '2026-12-19'}]},
])
def test_malformed_candidate_never_overwrites(environment, change):
    directory, _ = environment
    first = discovery.publish(directory, candidate(new()), now=NOW)
    path = directory / discovery.CACHE
    old_bytes = path.read_bytes()
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(new(**change)), now=NOW)
    assert path.read_bytes() == old_bytes
    assert discovery.read_discovery(directory) == first


@pytest.mark.parametrize('url', [
    'http://friends.example.org/sale', 'https://www.friends.example.org/sale',
    'https://friends.example.org.evil.example/sale', 'https://evil@friends.example.org/sale',
    'https://friends.example.org:443/sale', 'https://friends.example.org:/sale',
    'https://friends.example.org/sale#announcement', 'https://friends.example.org/sale#',
    'https://friends.example.org./sale', 'https://friends.example.org/a\\b',
    'https://friends.example.org/s%0aale', 'https://friends.example.org/s%5cale',
    'https://friends.example.org/<sale>', 'https://friends.example.org/\tsale',
    'https://friends.example.org/sale\u00a0', 'https://paloalto.example.org/another-library',
])
def test_organizer_url_is_exact_safe_https(environment, url):
    directory, _ = environment
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(new(source_url=url)), now=NOW)
    assert discovery.read_discovery(directory) is None


def test_url_host_case_and_strict_date_edges_are_normalized(environment):
    directory, _ = environment
    row, = discovery.publish(directory, candidate(new(
        source_url='HTTPS://FRIENDS.EXAMPLE.ORG/sale?q=used%20books',
        sessions=[{'date': '2027-02-11'}, {'date': '2026-11-26'}])), now=NOW)['records']
    assert row['source_url'] == 'https://friends.example.org/sale?q=used%20books'
    assert row['sessions'] == [{'date': '2026-11-26'}, {'date': '2027-02-11'}]


@pytest.mark.parametrize('source,profile', [
    ('https://WWW.FACEBOOK.COM/FriendsSale/posts/pfbidx0', FACEBOOK),
    ('https://facebook.com/permalink.php?story_fbid=135&id=1234',
     'https://www.facebook.com/profile.php?id=1234'),
    ('https://instagram.com/reel/AA_b-c/', INSTAGRAM),
    ('https://bsky.app/profile/friends.example.org/post/3km22', BLUESKY),
])
def test_social_permalinks_and_coverage_allow_reviewed_profiles(environment, source, profile):
    directory, _ = environment
    coverage = deepcopy(COVERAGE)
    coverage[LIBRARY] = {'status': 'partial', 'sources': [{'url': profile, 'status': 'checked'},
                                                         {'url': source, 'status': 'checked'}]}
    payload = discovery.publish(directory, candidate(new(source_kind='social', source_url=source,
                                                          profile_url=profile), coverage=coverage), now=NOW)
    assert discovery.read_discovery(directory) == payload


@pytest.mark.parametrize('source,profile', [
    (FACEBOOK, FACEBOOK),
    ('https://facebook.com/share/p/xx', FACEBOOK),
    ('https://facebook.com/Unreviewed/posts/123', FACEBOOK),
    ('https://facebook.com/permalink.php?story_fbid=135&id=4321',
     'https://facebook.com/profile.php?id=1234'),
    ('https://instagram.com/p/AA_b-c/', 'https://instagram.com/unreviewed/'),
    ('https://instagram.com/p/AA_b-c/', FACEBOOK),
    ('https://instagram.com/p/AA_b-c/', None),
    ('https://bsky.app/profile/friends.example.org.evil/post/3km22', BLUESKY),
])
def test_social_rejects_unverifiable_forms(environment, source, profile):
    directory, _ = environment
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(new(source_kind='social', source_url=source,
                                                    profile_url=profile)), now=NOW)


def test_cancellation_needs_organizer_and_matches_only_own_library(environment):
    directory, _ = environment
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(update(cancelled=True, source_kind='social',
            source_url='https://facebook.com/FriendsSale/posts/123', profile_url=FACEBOOK)), now=NOW)
    wrong_library = update()
    wrong_library.update(library_id='sccl', source_url='https://sccl.example.org/sale')
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(wrong_library), now=NOW)


def test_cancellation_cannot_target_ambiguous_key(environment):
    directory, listings = environment
    listings[LIBRARY]['events'].append({**BASE, 'location': 'Other location'})
    with pytest.raises(discovery.DiscoveryError, match='match_key does not identify'):
        discovery.publish(directory, candidate(update(cancelled=True)), now=NOW)


def test_cancellation_of_new_listing_retains_evidence_without_listing_it(environment):
    directory, _ = environment
    initial = new()
    discovery.publish(directory, candidate(initial), now=NOW)
    key = discovery.match_key(LIBRARY, initial)
    cancellation = new(match_key=key, cancelled=True)
    del cancellation['sessions']
    row, = discovery.publish(directory, candidate(cancellation), now=LATER)['records']
    assert row['cancelled'] and row['sessions'] == initial['sessions'] and row['match_key'] == key
    assert [row['title'] for row in discovery.context(directory, now=LATER)['listings'][LIBRARY]['events']] == [
        BASE['title']]


def test_coverage_schema_duplicates_and_invalid_version(environment):
    directory, _ = environment
    incomplete = deepcopy(COVERAGE)
    del incomplete['sccl']
    bad_sources = deepcopy(COVERAGE)
    bad_sources['sccl']['sources'] = [{'url': HOME, 'status': 'checked'}]
    for bad in (candidate(coverage=incomplete), candidate(coverage=bad_sources),
                {**candidate(), 'version': True}, {**candidate(), 'checked_at': NOW.isoformat()},
                candidate(new(), new()), candidate(new(title=BASE['title'], source_url=BASE['source_url'],
                                                        sessions=BASE['sessions']))):
        with pytest.raises(discovery.DiscoveryError):
            discovery.publish(directory, bad, now=NOW)
    assert discovery.read_discovery(directory) is None


def test_read_rejects_malformed_snapshot_and_publish_does_not_overwrite_it(environment):
    directory, _ = environment
    discovery.publish(directory, candidate(new()), now=NOW)
    path = directory / discovery.CACHE
    for bad in (b'{', b'{"version":1,"version":1}', b'{}', b' ' * (discovery.MAX_BYTES + 1)):
        path.write_bytes(bad)
        assert discovery.read_discovery(directory) is None
        with pytest.raises(discovery.DiscoveryError):
            discovery.publish(directory, candidate(), now=LATER)
        assert path.read_bytes() == bad


def test_file_cli_has_public_output_and_distinguishes_empty_from_invalid(environment, tmp_path, capsys, monkeypatch):
    directory, _ = environment
    monkeypatch.setattr(discovery, '_clock', lambda now: now or NOW)
    assert discovery.main(['context', str(directory)]) == 0
    assert json.loads(capsys.readouterr().out)['listings'][LIBRARY]['events'][0]['match_key']
    path = tmp_path / 'candidate.json'
    checked = {key: {'status': 'checked', 'sources': [
        {'url': HOME if key == LIBRARY else f'https://{key}.example.org/', 'status': 'checked'}]} for key in IDS}
    path.write_text(json.dumps(candidate(coverage=checked)))
    assert discovery.main(['publish', str(directory), str(path)]) == 0
    assert json.loads(capsys.readouterr().out)['result'] == 'verified_no_changes'
    path.write_text(json.dumps(candidate()))
    assert discovery.main(['publish', str(directory), str(path)]) == 0
    assert json.loads(capsys.readouterr().out)['result'] == 'no_records_reported'
    for bad in (b'{', b'{"version":1,"version":1}', b' ' * (discovery.MAX_BYTES + 1)):
        path.write_bytes(bad)
        with pytest.raises(SystemExit) as exc:
            discovery.main(['publish', str(directory), str(path)])
        assert exc.value.code == 1
        captured = capsys.readouterr()
        assert not captured.out and 'discovery' in captured.err


def test_does_not_follow_snapshot_or_public_directory_symlinks(environment, tmp_path):
    directory, _ = environment
    outside = tmp_path / 'elsewhere'
    outside.mkdir()
    public = directory / 'public-sales'
    public.symlink_to(outside, target_is_directory=True)
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(), now=NOW)
    assert list(outside.iterdir()) == []
    public.unlink()
    public.mkdir()
    secret = outside / 'keep'
    secret.write_text('unchanged')
    path = directory / discovery.CACHE
    path.symlink_to(secret)
    assert discovery.read_discovery(directory) is None
    with pytest.raises(discovery.DiscoveryError):
        discovery.publish(directory, candidate(), now=NOW)
    assert secret.read_text() == 'unchanged'


def test_failed_atomic_replace_leaves_last_snapshot_and_no_temp_file(environment, monkeypatch):
    directory, _ = environment
    first = discovery.publish(directory, candidate(new()), now=NOW)
    path = directory / discovery.CACHE
    old_bytes = path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(5, 'simulated write error')

    monkeypatch.setattr(discovery.os, 'replace', fail)
    with pytest.raises(discovery.DiscoveryError, match='simulated write error'):
        discovery.publish(directory, candidate(), now=LATER)
    assert path.read_bytes() == old_bytes
    assert list(path.parent.iterdir()) == [path]
    assert discovery.read_discovery(directory) == first


def test_competing_publishers_preserve_both_records(environment):
    directory, _ = environment
    barrier = Barrier(2)

    def submit(title):
        barrier.wait(timeout=5)
        return discovery.publish(directory, candidate(new(title=title)), now=NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ('February sale', 'December sale')))
    assert sorted(len(snapshot['records']) for snapshot in results) == [1, 2]
    assert {row['title'] for row in discovery.read_discovery(directory)['records']} == {'February sale', 'December sale'}
