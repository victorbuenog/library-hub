"""Local-only setup and operations; no secrets are accepted as arguments."""
import argparse
import getpass
import json
import sys
import unicodedata

from hub.config import Settings
from hub.libraries import validate_catalog_id, validate_catalog_spec
from hub.providers import Credentials, UnknownLibrary
from hub.store import Store, now
from hub.sync import ERRORS, SyncBusy, SyncService


EXPORT_ITEM_FIELDS = ('library_id', 'library_name', 'kind', 'title', 'status', 'due_date',
                      'pickup_deadline', 'item_id', 'author', 'pickup_location', 'queue_position', 'format', 'source_url', 'material_scope')


def _safe_text(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('Unexpected snapshot text type')
    # Remove terminal escapes/control and bidi-format characters, not ordinary Unicode.
    return ''.join(character for character in value if not unicodedata.category(character).startswith('C'))[:2000]


def export_snapshot(store: Store | None = None) -> dict:
    """Read-only local reminder API; requires Unix access, not a web session.

    Default access uses SQLite mode=ro and never loads the encryption key.
    The output is an explicit field whitelist, never a database/auth-state dump.
    """
    store = store or Store.open_readonly(Settings.from_env().data_dir)
    saved = store.read_snapshot()
    libraries = []
    names = {}
    catalogs = {}
    safe_errors = {**ERRORS, 'SyncInProgress':'Sync has not completed; previous snapshot retained.'}
    for state in saved['libraries']:
        identifier = validate_catalog_id(state['library_id'])
        spec = validate_catalog_spec(identifier, state['provider'], state['catalog_url'])
        catalogs[identifier] = spec
        names[identifier] = _safe_text(state['name'])
        code = state['error_code']
        if code is not None and code not in safe_errors:
            code = 'SyncFailed'
        libraries.append({
            'library_id':identifier, 'name':names[identifier],
            'connected':bool(state['connected']), 'last_attempt':state['last_attempt'],
            'last_success':state['last_success'], 'stale':bool(state['stale']),
            'error_code':code, 'error':safe_errors.get(code),
        })
    cards = {card['card_id']:card for card in saved.get('cards', [])}
    items = []
    for item in saved['items']:
        if item.get('library_id') not in names or item.get('kind') not in ('loan', 'hold'):
            raise ValueError('Invalid item in saved snapshot')
        value = {key:_safe_text(item.get(key)) for key in EXPORT_ITEM_FIELDS if key != 'queue_position'}
        scope = item.get('material_scope', 'physical')
        if scope not in ('physical', 'unclassified'):
            raise ValueError('Invalid saved material scope')
        value['material_scope'] = scope
        value['library_name'] = names[item['library_id']]
        # Optional v1 extension: take nonsecret card identity from the SAME
        # coherent read as the items, never from a later metadata query or raw
        # provider fields. No masks, account keys or credentials are exported.
        if item.get('card_id') is not None:
            card = cards.get(item['card_id'])
            if card is None or card['library_id'] != item['library_id']:
                raise ValueError('Invalid card membership in saved snapshot')
            value['card_id'] = _safe_text(card['card_id'])
            value['card_label'] = _safe_text(card['label'])
        route = 'checkedout' if item['kind'] == 'loan' else 'holds'
        spec = catalogs[item['library_id']]
        canonical = spec['catalog_url'] if spec['provider'] == 'vega' else spec['catalog_url'] + f'/v2/{route}'
        allowed_sources = (canonical,) if spec['provider'] == 'vega' else (None, canonical)
        if item.get('source_url') not in allowed_sources:
            raise ValueError('Unsafe source URL in saved snapshot')
        position = item.get('queue_position')
        if position is not None and (type(position) is not int or position < 0):
            raise ValueError('Invalid queue position')
        value['queue_position'] = position
        items.append(value)
    return {'schema_version':1, 'exported_at':now(), 'libraries':libraries, 'items':items}



class SafeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally echoes rejected arguments, which could be misplaced secrets.
        self.print_usage(sys.stderr)
        self.exit(2, 'Invalid command arguments. Use --help; never pass credentials as arguments.\n')


def main(argv=None):
    parser = SafeParser(description='Private Library Hub local administration')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('admin', help='Create/reset dashboard password using hidden terminal prompts')
    connect = commands.add_parser('connect', help='Store encrypted library credentials using hidden terminal prompts')
    connect.add_argument('library')
    sync = commands.add_parser('sync', help='Sync once; nonzero exit for unavailable/failed libraries')
    sync.add_argument('library', nargs='?')
    commands.add_parser('status', help='Print nonsecret connection and sync status')
    commands.add_parser('export', help='Read-only sanitized snapshot JSON for local reminders; no web login or key needed')
    commands.add_parser('serve', help='Run loopback backend on 127.0.0.1:8731; HTTPS proxy required')
    args = parser.parse_args(argv)
    if args.command in ('admin', 'connect') and not sys.stdin.isatty():
        print('Setup requires an interactive terminal; do not pipe credentials.', file=sys.stderr)
        return 2
    try:
        settings = Settings.from_env()
        if args.command == 'serve':
            import uvicorn
            uvicorn.run('hub.app:app', host='127.0.0.1', port=8731, proxy_headers=True,
                        forwarded_allow_ips='127.0.0.1', access_log=False)
            return 0
        store = Store.open_readonly(settings.data_dir) if args.command == 'export' else Store(settings.data_dir)
        if args.command == 'export':
            print(json.dumps(export_snapshot(store), indent=2))
        elif args.command == 'admin':
            password = getpass.getpass('New dashboard password (14+ characters): ')
            confirm = getpass.getpass('Confirm dashboard password: ')
            if password != confirm:
                print('Passwords did not match; unchanged.', file=sys.stderr)
                return 2
            store.set_admin_password(password)
            print('Dashboard password saved. Existing sessions revoked.')
        elif args.command == 'connect':
            store.require_library(args.library, include_disabled=True)
            card = getpass.getpass('Library card number (hidden): ')
            pin = getpass.getpass('Library PIN/password (hidden): ')
            store.set_credentials(args.library, Credentials(card, pin))
            print(f'{args.library}: encrypted credentials saved; previous snapshot cleared. Run ./hubctl sync {args.library}.')
            print('Live connector is wired, but authenticated account access has not yet been validated. No success is assumed.')
        elif args.command == 'status':
            print(json.dumps({'libraries':store.status()}, indent=2))
        elif args.command == 'sync':
            result = SyncService(store).sync(args.library)
            print(json.dumps(result, indent=2))
            return 0 if all(value['ok'] for value in result.values()) else 1
        return 0
    except (EOFError, KeyboardInterrupt):
        print('\nCancelled; no credential value is printed.', file=sys.stderr)
        return 130
    except SyncBusy:
        print('Another sync or credential update is in progress; try later.', file=sys.stderr)
        return 1
    except UnknownLibrary:
        print('Unsupported library identifier', file=sys.stderr)
        return 2
    except ValueError:
        print('Invalid input/configuration. Password requires 14–1024 characters; credential fields require 1–1024 characters; allowlists must be explicit HTTPS origins/hosts.', file=sys.stderr)
        return 2
    except Exception:
        # Never print arbitrary exception messages: third-party errors can embed secrets.
        print('Local operation failed. Check state directory ownership/permissions and encryption key. No secret details are printed.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
