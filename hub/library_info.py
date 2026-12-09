"""Verified public branch metadata for the Library Info view."""
from datetime import datetime
import json
from pathlib import Path
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

DATA_PATH = Path(__file__).with_name('library_locations.json')
LA = ZoneInfo('America/Los_Angeles')
WEEKDAYS = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
LOCATIONS = json.loads(DATA_PATH.read_text(encoding='utf-8'))


def build_groups(libraries):
    """Join registered catalogs to vetted public location data, preserving names."""
    groups = []
    for library in libraries:
        library_id = library['library_id']
        info = LOCATIONS.get(library_id)
        branches = []
        for raw in info['branches'] if info else ():
            branch = dict(raw)
            raw_hours = raw.get('hours') or {}
            branch['hours'] = {
                day: raw_hours.get(day, raw_hours.get(day.lower(), 'Hours unavailable'))
                for day in WEEKDAYS
            }
            address = str(raw.get('address') or '')
            branch.setdefault('directions_url', '')
            if not branch['directions_url'] and address:
                branch['directions_url'] = (
                    'https://www.google.com/maps/search/?api=1&query=' + quote_plus(address)
                )
            branches.append(branch)
        groups.append({
            'library_id': library_id,
            'name': library['name'],
            'branches': branches,
            'source_url': info.get('source_url') if info else None,
            'verified_on': info.get('verified_on') if info else None,
        })
    return groups


def local_today(now=None):
    """Return today's weekday in the dashboard's Los Angeles timezone."""
    now = now or datetime.now(LA)
    if now.tzinfo is None:
        now = now.replace(tzinfo=LA)
    else:
        now = now.astimezone(LA)
    return WEEKDAYS[now.weekday()]
