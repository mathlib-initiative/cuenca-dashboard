"""Command-line entry points of the Cuenca dashboard."""
import argparse
import http.client
import json
import signal
import subprocess
import sys

from . import OBSERVER_API, __version__
from .app import Dashboard, Server, handler, listen_address, read_config
from . import install, public

DEFAULT_CONFIG = '/etc/cuenca-dashboard/config.json'


def serve(args):
    app = Dashboard(read_config(args.config))
    address, port = listen_address(app.cfg['listen'])
    # Stop cleanly when systemd or a container runtime sends SIGTERM.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with Server((str(address), port), handler(app)) as server:
        print('cuenca-dashboard ' + __version__ + ' listens on ' + app.cfg['listen'], file=sys.stderr, flush=True)
        server.serve_forever()


def check_config(args):
    cfg = read_config(args.config)
    if not args.no_credentials:
        Dashboard(cfg)
    print(json.dumps(dict(valid=True, credentials_checked=not args.no_credentials)))


def healthcheck(args):
    address, port = listen_address(read_config(args.config)['listen'])
    host = '127.0.0.1' if address.is_unspecified else str(address)
    connection = http.client.HTTPConnection(host, port, timeout=args.timeout)
    try:
        connection.request('GET', '/healthz')
        response = connection.getresponse()
        response.read(4096)
        healthy = response.status == 200
    except (OSError, http.client.HTTPException):
        healthy = False
    finally:
        connection.close()
    if not healthy:
        sys.exit('cuenca-dashboard is not healthy')


def install_systemd(args):
    result = install.install(args.archive, args.sha256, config_path=args.config, dry_run=args.dry_run)
    print(json.dumps(result, indent=None if not args.dry_run else 2))


def version(args):
    print(json.dumps(dict(name='cuenca-dashboard', version=__version__, observer_api=OBSERVER_API)))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='cuenca-dashboard', description='Read-only Cuenca build dashboard.')
    commands = parser.add_subparsers(dest='command', required=True)

    command = commands.add_parser('serve', help='serve the dashboard')
    command.add_argument('--config', default=DEFAULT_CONFIG)
    command.set_defaults(run=serve)

    command = commands.add_parser('public-page', help='write public build results to index.html')
    command.add_argument('--observer-url', required=True)
    command.add_argument('--observer-token-file', required=True)
    selection = command.add_mutually_exclusive_group(required=True)
    selection.add_argument('--cache-config', help='include projects with a public cache store')
    selection.add_argument('--approvals', help='restrict results to an explicit list of commits')
    command.add_argument('--directory', required=True)
    command.set_defaults(run=public.publish)

    command = commands.add_parser('check-config', help='validate the configuration and credentials')
    command.add_argument('--config', default=DEFAULT_CONFIG)
    command.add_argument('--no-credentials', action='store_true',
                         help='validate the configuration without reading the credential files')
    command.set_defaults(run=check_config)

    command = commands.add_parser('healthcheck', help='check the local liveness endpoint')
    command.add_argument('--config', default=DEFAULT_CONFIG)
    command.add_argument('--timeout', type=float, default=3.0)
    command.set_defaults(run=healthcheck)

    command = commands.add_parser('install-systemd', help='install a release as a systemd service (root)')
    command.add_argument('--archive', required=True, help='release archive (.pyz)')
    command.add_argument('--sha256', required=True, help='archive SHA-256 from the release manifest')
    command.add_argument('--config', default=DEFAULT_CONFIG)
    command.add_argument('--dry-run', action='store_true', help='validate inputs and print the unit; change nothing')
    command.set_defaults(run=install_systemd)

    command = commands.add_parser('version', help='print the version and observer API')
    command.set_defaults(run=version)

    args = parser.parse_args(argv)
    try:
        args.run(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit('cuenca-dashboard: ' + str(exc))

