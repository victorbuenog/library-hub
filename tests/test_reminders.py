"""Synthetic only: no accounts, network, clocks, files, or Discord delivery."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import unittest
from zoneinfo import ZoneInfo

from hub.reminders import chunk_discord_text, plan_reminders


LA = ZoneInfo('America/Los_Angeles')
NOW = datetime(2026, 11, 12, 9, tzinfo=LA)


def loan(item_id='loan-1', title='Synthetic physical book', due='2026-11-13'):
    return {'id': item_id, 'title': title, 'due_date': due}


def hold(item_id='hold-1', title='Synthetic ready book', status='ready', pickup: str | None = '2026-11-13'):
    return {'id': item_id, 'title': title, 'status': status,
            'pickup_by': pickup, 'pickup_location': 'Synthetic Main branch'}


def library(library_id='paloalto', name='Palo Alto City Library', **changes):
    value = {'library_id': library_id, 'name': name, 'connected': True,
             'last_success': NOW.isoformat(), 'error': None, 'loans': [], 'holds': []}
    value.update(changes)
    return value


def snapshot(*libraries):
    return {'schema_version': 1, 'libraries': list(libraries)}


class ReminderTests(unittest.TestCase):
    def test_empty_and_unconnected_are_silent(self):
        for data in (snapshot(), snapshot(library()), snapshot(library(
                connected=False, last_success=None, error='private failure',
                loans=[loan(due='2020-01-01')], holds=[hold()]))):
            with self.subTest(data=data):
                self.assertEqual(plan_reminders(data, NOW), {'text': '', 'fingerprints': []})

    def test_loan_milestones_and_catchup(self):
        for days, expected in [(5, None), (4, None), (3, 'due in 3 days'),
                               (2, 'due in 2 days'), (1, 'due tomorrow'),
                               (0, 'due today'), (-1, 'OVERDUE by 1 day'),
                               (-7, 'OVERDUE by 7 days')]:
            due = (NOW.date() + timedelta(days=days)).isoformat()
            result = plan_reminders(snapshot(library(loans=[loan(due=due)])), NOW)
            with self.subTest(days=days):
                if expected:
                    self.assertIn(expected, result['text'])
                    self.assertEqual(len(result['fingerprints']), 1)
                else:
                    self.assertEqual(result['text'], '')

    def test_day2_catchup_not_repeated_if_day3_delivered(self):
        data = snapshot(library(loans=[loan(due='2026-11-15')]))
        first = plan_reminders(data, NOW)
        next_day = NOW + timedelta(days=1)
        data['libraries'][0]['last_success'] = next_day.isoformat()
        self.assertEqual(plan_reminders(data, next_day, first['fingerprints'])['text'], '')
        self.assertIn('catch-up', plan_reminders(data, next_day)['text'])

    def test_same_day_dedupe_and_pure_ack_semantics(self):
        data = snapshot(library(loans=[loan()]))
        delivered = set()
        original = deepcopy(data)
        first = plan_reminders(data, NOW, delivered)
        self.assertEqual(plan_reminders(data, NOW, delivered), first)
        self.assertEqual(data, original)
        self.assertEqual(delivered, set())
        self.assertEqual(set(first), {'text', 'fingerprints'})
        self.assertEqual(plan_reminders(data, NOW, first['fingerprints']),
                         {'text': '', 'fingerprints': []})

    def test_missed_milestones_collapse_to_current(self):
        result = plan_reminders(snapshot(library(loans=[loan(due='2026-11-01')])), NOW)
        self.assertEqual(len(result['fingerprints']), 1)
        self.assertEqual(result['text'].count('Synthetic physical book'), 1)
        self.assertNotIn('due tomorrow', result['text'])

    def test_overdue_repeats_daily_not_intraday(self):
        data = snapshot(library(loans=[loan(due='2026-11-11')]))
        first = plan_reminders(data, NOW)
        self.assertEqual(plan_reminders(data, NOW + timedelta(hours=1),
                                        first['fingerprints'])['text'], '')
        tomorrow = NOW + timedelta(days=1)
        data['libraries'][0]['last_success'] = tomorrow.isoformat()
        second = plan_reminders(data, tomorrow, first['fingerprints'])
        self.assertIn('OVERDUE by 2 days', second['text'])
        self.assertTrue(set(first['fingerprints']).isdisjoint(second['fingerprints']))

    def test_due_date_revision_changes_fingerprint(self):
        data = snapshot(library(loans=[loan(due='2026-11-11')]))
        first = plan_reminders(data, NOW)
        data['libraries'][0]['loans'][0]['due_date'] = '2026-11-10'
        second = plan_reminders(data, NOW, first['fingerprints'])
        self.assertIn('OVERDUE', second['text'])
        self.assertNotEqual(first['fingerprints'], second['fingerprints'])

    def test_all_libraries_and_distinct_copies_are_preserved(self):
        data = snapshot(
            library(loans=[loan('copy-a'), loan('copy-b')]),
            library('sjpl', 'San José Public Library', loans=[loan('copy-a')]),
            library('sunnyvale', 'Sunnyvale Public Library', loans=[loan('copy-a')]))
        result = plan_reminders(data, NOW)
        self.assertEqual(result['text'].count('Synthetic physical book'), 4)
        self.assertEqual(len(set(result['fingerprints'])), 4)
        for name in ['Palo Alto City Library', 'San José Public Library', 'Sunnyvale Public Library']:
            self.assertIn(name, result['text'])

    def test_duplicate_transaction_is_not_a_second_copy(self):
        result = plan_reminders(snapshot(library(loans=[loan(), loan()])), NOW)
        self.assertEqual(len(result['fingerprints']), 1)
        self.assertEqual(result['text'].count('Synthetic physical book'), 1)
        data = snapshot(library(loans=[loan(), loan(title='Conflicting title')]))
        with self.assertRaisesRegex(ValueError, '^Invalid reminder snapshot$'):
            plan_reminders(data, NOW)

    def test_la_midnight_utc_and_dst(self):
        data = snapshot(library(last_success='2026-11-13T07:30:00+00:00',
                                loans=[loan(due='2026-11-13')]))
        before = datetime(2026, 11, 13, 7, 59, tzinfo=timezone.utc)
        after = datetime(2026, 11, 13, 8, 0, tzinfo=timezone.utc)
        first = plan_reminders(data, before)
        self.assertIn('due tomorrow', first['text'])
        self.assertIn('due today', plan_reminders(data, after, first['fingerprints'])['text'])
        for when in [datetime(2026, 3, 8, 9, 30, tzinfo=timezone.utc),
                     datetime(2026, 3, 8, 10, 30, tzinfo=timezone.utc)]:
            spring = snapshot(library(last_success=when.isoformat(),
                                      loans=[loan(due='2026-03-08')]))
            self.assertIn('due today', plan_reminders(spring, when)['text'])

    def test_naive_now_rejected(self):
        with self.assertRaisesRegex(ValueError, 'timezone-aware'):
            plan_reminders(snapshot(), datetime(2026, 11, 12))

    def test_ready_unknown_date_announces_once(self):
        data = snapshot(library(holds=[hold(pickup=None)]))
        first = plan_reminders(data, NOW)
        self.assertIn('Ready for pickup', first['text'])
        self.assertIn('pickup deadline unknown', first['text'])
        self.assertIn('Synthetic Main branch', first['text'])
        self.assertEqual(len(first['fingerprints']), 1)
        later = NOW + timedelta(days=1)
        data['libraries'][0]['last_success'] = later.isoformat()
        self.assertEqual(plan_reminders(data, later, first['fingerprints'])['text'], '')

    def test_ready_and_deadline_combined_not_duplicate_title(self):
        result = plan_reminders(snapshot(library(holds=[hold()])), NOW)
        self.assertIn('Ready for pickup', result['text'])
        self.assertIn('pickup deadline tomorrow', result['text'])
        self.assertEqual(result['text'].count('Synthetic ready book'), 1)
        self.assertEqual(len(result['fingerprints']), 2)

    def test_hold_milestones_after_readiness_ack(self):
        data = snapshot(library(holds=[hold(pickup=None)]))
        readiness = plan_reminders(data, NOW)['fingerprints']
        for days, expected in [(4, None), (3, 'pickup deadline in 3 days'),
                               (2, 'pickup deadline in 2 days'), (1, 'pickup deadline tomorrow'),
                               (0, 'pickup deadline today'), (-1, 'pickup deadline passed')]:
            data['libraries'][0]['holds'][0]['pickup_by'] = (
                NOW.date() + timedelta(days=days)).isoformat()
            result = plan_reminders(data, NOW, readiness)
            with self.subTest(days=days):
                if expected:
                    self.assertIn(expected, result['text'])
                    self.assertEqual(len(result['fingerprints']), 1)
                else:
                    self.assertEqual(result['text'], '')

    def test_hold_catchup_and_overdue_daily(self):
        data = snapshot(library(holds=[hold(pickup='2026-11-15')]))
        first = plan_reminders(data, NOW)
        later = NOW + timedelta(days=1)
        data['libraries'][0]['last_success'] = later.isoformat()
        self.assertEqual(plan_reminders(data, later, first['fingerprints'])['text'], '')
        data['libraries'][0]['holds'][0]['pickup_by'] = '2026-11-11'
        second = plan_reminders(data, NOW, first['fingerprints'])
        self.assertIn('may no longer be available', second['text'])
        self.assertIn('check your library account', second['text'])
        self.assertNotIn('Ready for pickup', second['text'])
        third = plan_reminders(data, later, first['fingerprints'] + second['fingerprints'])
        self.assertIn('pickup deadline passed', third['text'])

    def test_nonready_and_paused_holds_ignore_dates(self):
        for status in ['pending', 'paused', 'in_transit', 'cancelled', 'expired', 'ready soon', 'Ready']:
            with self.subTest(status=status):
                result = plan_reminders(snapshot(library(holds=[hold(status=status,
                                                                     pickup='2020-01-01')])), NOW)
                self.assertEqual(result['text'], '')

    def test_expiry_date_never_used(self):
        entry = hold(pickup=None)
        entry.update({'expiryDate': '2026-11-12', 'expiry_date': '2026-11-12',
                      'pickupByDate': '2026-11-12'})
        result = plan_reminders(snapshot(library(holds=[entry])), NOW)
        self.assertIn('pickup deadline unknown', result['text'])
        self.assertNotIn('deadline today', result['text'])
        self.assertEqual(len(result['fingerprints']), 1)

    def test_stale_threshold_is_strict_two_hours(self):
        for age, stale in [(timedelta(hours=2), False),
                           (timedelta(hours=2, seconds=1), True)]:
            result = plan_reminders(snapshot(library(
                last_success=(NOW - age).isoformat(), loans=[loan()])), NOW)
            with self.subTest(age=age):
                self.assertEqual('STALE' in result['text'], stale)
                self.assertEqual(len(result['fingerprints']), 2 if stale else 1)

    def test_stale_age_uses_elapsed_utc_time_at_fall_dst(self):
        now = datetime(2026, 11, 1, 9, tzinfo=LA)
        data = snapshot(library(last_success=datetime(2026, 10, 31, 9, tzinfo=LA).isoformat()))
        self.assertIn('STALE', plan_reminders(data, now)['text'])

    def test_failure_warns_once_daily_but_never_hides_cached_urgent_item(self):
        data = snapshot(library(error='secret raw failure <html> private-token',
                                loans=[loan(due='2026-11-11')]))
        first = plan_reminders(data, NOW)
        self.assertIn('STALE', first['text'])
        self.assertIn('last successful check:', first['text'])
        self.assertIn('OVERDUE', first['text'])
        self.assertNotIn('private-token', first['text'])
        self.assertEqual(len(first['fingerprints']), 2)
        self.assertEqual(plan_reminders(data, NOW, first['fingerprints'])['text'], '')
        data['libraries'][0]['loans'].append(loan('second-copy'))
        second = plan_reminders(data, NOW, first['fingerprints'])
        self.assertIn('STALE', second['text'])
        self.assertIn('last successful check:', second['text'])
        self.assertEqual(len(second['fingerprints']), 1)  # warning already ACKed
        tomorrow = plan_reminders(data, NOW + timedelta(days=1), first['fingerprints'])
        self.assertEqual(len(tomorrow['fingerprints']), 3)

    def test_missing_invalid_and_future_success_are_stale(self):
        for success in [None, 'bad private-token', '2026-11-12T09:00:00',
                        (NOW + timedelta(seconds=1)).isoformat()]:
            with self.subTest(success=success):
                result = plan_reminders(snapshot(library(last_success=success)), NOW)
                self.assertIn('STALE', result['text'])
                self.assertNotIn('private-token', result['text'])
                self.assertEqual(len(result['fingerprints']), 1)

    def test_warning_dedupe_survives_error_change(self):
        data = snapshot(library(error='one'))
        first = plan_reminders(data, NOW)
        data['libraries'][0]['error'] = 'different'
        self.assertEqual(plan_reminders(data, NOW, first['fingerprints'])['text'], '')

    def test_mentions_html_controls_and_unknown_fields_not_exposed(self):
        malicious = '<b>@everyone</b> <@123> &lt;@&456&gt; @here\n<script>SECRET</script>\u202e'
        entry = loan(title=malicious)
        entry['credentials'] = 'PRIVATE-CREDENTIAL'
        data = snapshot(library(name='<i>@everyone library</i>', loans=[entry],
                                error='PRIVATE-ERROR', cookie='PRIVATE-COOKIE'))
        result = plan_reminders(data, NOW)
        text = result['text']
        for unsafe in ['@everyone', '@here', '@123', '@&456', '<', '>', 'SECRET',
                       '\u202e', 'PRIVATE-CREDENTIAL', 'PRIVATE-ERROR', 'PRIVATE-COOKIE']:
            self.assertNotIn(unsafe, text)
        self.assertIn('@\u200beveryone', text)
        self.assertIn('@\u200b123', text)
        self.assertNotIn('loan-1', json.dumps(result))  # IDs only inside a hash

    def test_return_wording_no_renewal_or_branch_promise(self):
        result = plan_reminders(snapshot(library(loans=[loan()])), NOW)
        self.assertIn('return or check renewal availability in your library account', result['text'])
        self.assertNotIn('return to', result['text'])
        self.assertNotIn('automatically renew', result['text'])

    def test_order_independent_and_json_roundtrip(self):
        libraries = [library(loans=[loan('b', 'B'), loan('a', 'A')]),
                     library('sjpl', 'San José Public Library', holds=[hold()])]
        first = plan_reminders(snapshot(*libraries), NOW)
        libraries.reverse()
        libraries[1]['loans'].reverse()
        self.assertEqual(first, plan_reminders(json.loads(json.dumps(snapshot(*libraries))), NOW))
        self.assertEqual(len(first['fingerprints']), len(set(first['fingerprints'])))

    def test_invalid_schema_is_rejected_without_echoing_values(self):
        invalid = [None, {}, {'schema_version': True, 'libraries': []},
                   snapshot(library(loans=[{'title': 'private-value', 'due_date': None}])),
                   snapshot(library(loans=[loan(due='2026-02-30')])),
                   snapshot(library(loans=[loan(due='20261113')])),
                   snapshot(library(holds=[hold(pickup='2026-11-13T00:00:00Z')])),
                   snapshot(library(connected='false')), snapshot(library(), library())]
        for data in invalid:
            with self.subTest(data=data):
                with self.assertRaisesRegex(ValueError, '^Invalid reminder snapshot$'):
                    plan_reminders(data, NOW)

    def test_chunking_is_lossless_utf16_bounded_and_deterministic(self):
        title = 'Long synthetic title ' + '\U0001f4d6' * 2100
        data = snapshot(library(loans=[loan('a', title), loan('b', title)]))
        text = plan_reminders(data, NOW)['text']
        chunks = chunk_discord_text(text)
        self.assertGreater(len(chunks), 2)
        self.assertEqual(''.join(chunks), text)
        self.assertEqual(chunks, chunk_discord_text(text))
        self.assertTrue(all(0 < len(c.encode('utf-16-le')) // 2 <= 2000 for c in chunks))
        self.assertEqual(text.count(title), 2)
        self.assertEqual(chunk_discord_text(''), [])
        for limit in [0, 1, 2001, True]:
            with self.assertRaises(ValueError):
                chunk_discord_text(text, limit)


if __name__ == '__main__':
    unittest.main()
