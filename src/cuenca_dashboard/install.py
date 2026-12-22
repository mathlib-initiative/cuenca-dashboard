"""Install a dashboard release as a hardened systemd service on this host.

The operator supplies the release archive, its SHA-256 from the release
manifest, the configuration, and the private credential files of the login
mode: the observer token, plus the viewer password for password login.
Installation changes only the dashboard service; it does not contact the build
cluster.
"""
import hashlib
import http.client
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

from .app import CREDENTIAL_FIELDS, auth_mode, listen_address, read_config, secret

SERVICE = 'cuenca-dashboard.service'
ETC = Path('/etc/cuenca-dashboard')
OPT = Path('/opt/cuenca-dashboard')
UNIT_DIRECTORY = Path('/etc/systemd/system')
PYTHON = '/usr/bin/python3'
ARCHIVE = 'cuenca-dashboard.pyz'
CREDENTIAL_DIRECTORY = Path('/run/credentials') / SERVICE
# systemd credential name -> configuration field that names it.
CREDENTIALS = {'observer-token': 'observer_token_file', 'viewer-password': 'password_file'}
MAX_ARCHIVE = 1024 * 1024
DIGEST = re.compile(r'[0-9a-f]{64}\Z')


def credentials(cfg):
    """Return the systemd credentials of the configured login mode.

    GitHub login has no viewer password: the session belongs to the sign-in
    service, and the dashboard holds only the observer token.
    """
    fields = CREDENTIAL_FIELDS[auth_mode(cfg)]
    return {name: field for name, field in CREDENTIALS.items() if field in fields}


def atomic(path, content, mode):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    if path.is_symlink() or path.parent.resolve() != path.parent:
        raise ValueError('installation path is redirected')
    fd, temporary = tempfile.mkstemp(prefix='.cuenca-dashboard-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def unit(archive, config_path, names=tuple(CREDENTIALS)):
    credentials = ''.join('LoadCredential=' + name + ':' + str(ETC / name) + '\n' for name in names)
    return f'''[Unit]
Description=Cuenca dashboard (read-only)
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
DynamicUser=yes
CapabilityBoundingSet=
{credentials}ExecStart={PYTHON} -I {archive} serve --config {config_path}
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryMax=384M
TasksMax=32
CPUQuota=100%
LimitNOFILE=256

[Install]
WantedBy=multi-user.target
'''.encode()


def wait_http(host, port, path, status, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        connection = http.client.HTTPConnection(host, port, timeout=2)
        try:
            connection.request('GET', path)
            response = connection.getresponse()
            response.read(4096)
            if response.status == status:
                return
        except (OSError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        time.sleep(0.5)
    raise RuntimeError('dashboard service did not become ready')


def install(archive, sha256, config_path=ETC / 'config.json', dry_run=False, root=Path('/'),
            runner=subprocess.run, wait=wait_http, require_root=True):
    """Install or reactivate one release. Pass root only in tests."""
    if not isinstance(sha256, str) or not DIGEST.fullmatch(sha256):
        raise ValueError('sha256 must be 64 lowercase hexadecimal characters')
    if require_root and not dry_run and os.geteuid() != 0:
        raise ValueError('installation requires root')
    config_path = Path(config_path)
    if not config_path.is_absolute():
        raise ValueError('configuration path must be absolute')
    local = lambda path: Path(root) / Path(path).relative_to('/')

    with open(archive, 'rb') as stream:
        content = stream.read(MAX_ARCHIVE + 1)
    if len(content) > MAX_ARCHIVE:
        raise ValueError('release archive exceeds bound')
    if hashlib.sha256(content).hexdigest() != sha256:
        raise ValueError('release archive does not match the expected SHA-256')

    cfg = read_config(local(config_path))
    needed = credentials(cfg)
    for name, field in needed.items():
        if Path(cfg[field]) != CREDENTIAL_DIRECTORY / name:
            raise ValueError(field + ' must be ' + str(CREDENTIAL_DIRECTORY / name) + ' for the systemd service')
    # The service's dynamic user reads the configuration; nobody else may change it.
    info = local(config_path).stat()
    if not info.st_mode & 0o004 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
        raise ValueError('configuration must be a world-readable file that only its owner can change')
    address, port = listen_address(cfg['listen'])
    host = '127.0.0.1' if address.is_unspecified else str(address)

    release = OPT / 'releases' / sha256
    text = unit(release / ARCHIVE, config_path, tuple(needed))
    if dry_run:
        return dict(dry_run=True, service=SERVICE, release=sha256, unit=text.decode())

    for name in needed:
        secret(local(ETC / name))

    target = local(release / ARCHIVE)
    if target.exists() and target.read_bytes() != content:
        raise ValueError('immutable release differs')
    atomic(target, content, 0o644)
    # Make release ancestors traversable to the service's dynamic user.
    for directory in (release, release.parent, release.parent.parent):
        local(directory).chmod(0o755)

    # Validate the dormant release against the configuration before activation.
    runner([PYTHON, '-I', str(release / ARCHIVE), 'check-config', '--config', str(config_path), '--no-credentials'],
           check=True, capture_output=True, timeout=15)
    atomic(local(UNIT_DIRECTORY / SERVICE), text, 0o644)
    runner(['systemctl', 'daemon-reload'], check=True)
    runner(['systemctl', 'enable', SERVICE], check=True, capture_output=True)
    runner(['systemctl', 'restart', SERVICE], check=True)
    runner(['systemctl', 'is-active', '--quiet', SERVICE], check=True)
    wait(host, port, '/healthz', 200)
    # Enabling the public home page never opens the queue API.
    if 'public_results_dir' in cfg:
        wait(host, port, '/', 200)
        wait(host, port, '/api/queue', 401)
    else:
        wait(host, port, '/', 401)
    return dict(service=SERVICE, release=sha256, listen=cfg['listen'], read_only=True)
