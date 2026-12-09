"""Produce bounded, public-only search leads for the Hermes Library Hub job.

This helper never searches, publishes, or reads a patron database itself.
Hermes executes the planned web searches and validates any findings separately.
"""
from datetime import date
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit

from hub.sale_discovery import context

SOCIAL = '(site:facebook.com OR site:instagram.com OR site:bsky.app)'
NETWORKS = {
    'mountainview': 'Friends of the Mountain View Library',
    'paloalto': 'Friends of the Palo Alto Library FOPAL',
    'sccl': 'Santa Clara County Library District Friends',
    'sjpl': 'San José Public Library Friends',
    'sunnyvale': 'Friends of the Sunnyvale Public Library',
}


def make_plan(public):
    today, until = public['today'], public['until']
    queries = []
    for library, label in NETWORKS.items():
        queries.append({'library': library, 'kind': 'new announcements', 'query':
                        f'"{label}" upcoming book media sales {today} to {until} official dates DVDs members preview'})
        seen = set()
        for event in public['listings'][library]['events']:
            if event['match_key'] in seen:
                continue
            dates = sorted({s['date'] for s in event['sessions'] if today <= s['date'] <= until})
            if not dates:
                continue
            seen.add(event['match_key'])
            occurrences = ' OR '.join('"'+date.fromisoformat(value).strftime('%B %-d')+'"' for value in dates)
            title = ' '.join(event['title'].split())[:140]
            host = urlsplit(event['source_url']).hostname
            queries.append({'library': library, 'kind': 'sale social', 'match_key': event['match_key'],
                            'title': title, 'dates': dates, 'query':
                            f'{SOCIAL} {title} ({occurrences}) {dates[0][:4]} book sale DVDs prices previews'})
            if host:
                queries.append({'library': library, 'kind': 'sale organizer', 'match_key': event['match_key'],
                                'title': title, 'dates': dates, 'query':
                                f'site:{host} {title} ({occurrences}) {dates[0][:4]} sale DVDs films prices preview'})
    return queries


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: python -m hub.sale_search_plan DATA_DIRECTORY')
    print(json.dumps(make_plan(context(Path(sys.argv[1]))), ensure_ascii=False))
