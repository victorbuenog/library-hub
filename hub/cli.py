"""Local-only setup and operations; no secrets are accepted as arguments."""
import argparse
import getpass
import json
import sys

from hub.config import Settings
from hub.providers import Credentials, LIBRARIES
from hub.store import Store
from hub.sync import SyncBusy, SyncService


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
    connect.add_argument('library', choices=list(LIBRARIES))
    sync = commands.add_parser('sync', help='Sync once; nonzero exit for unavailable/failed libraries')
    sync.add_argument('library', nargs='?', choices=list(LIBRARIES))
    commands.add_parser('status', help='Print nonsecret connection and sync status')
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
        store = Store(settings.data_dir)
        if args.command == 'admin':
            password = getpass.getpass('New dashboard password (14+ characters): ')
            confirm = getpass.getpass('Confirm dashboard password: ')
            if password != confirm:
                print('Passwords did not match; unchanged.', file=sys.stderr)
                return 2
            store.set_admin_password(password)
            print('Dashboard password saved. Existing sessions revoked.')
        elif args.command == 'connect':
            card = getpass.getpass('Library card number (hidden): ')
            pin = getpass.getpass('Library PIN/password (hidden): ')
            store.set_credentials(args.library, Credentials(card, pin))
            print(f'{args.library}: encrypted credentials saved; previous snapshot cleared. Run ./hubctl sync {args.library}.')
            print('Live connector is not integrated yet; sync reports ConnectorUnavailable explicitly.')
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
    except ValueError:
        print('Invalid input/configuration. Password requires 14–1024 characters; credential fields require 1–1024 characters; allowlists must be explicit HTTPS origins/hosts.', file=sys.stderr)
        return 2
    except Exception:
        # Never print arbitrary exception messages: third-party errors can embed secrets.
        print('Local operation failed. Check state directory ownership/permissions and encryption key. No secret details are printed.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
