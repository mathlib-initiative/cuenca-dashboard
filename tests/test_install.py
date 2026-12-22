"""systemd installation into a temporary root with a recording command runner."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from cuenca_dashboard import install

SERVICE_CREDENTIALS = '/run/credentials/cuenca-dashboard.service/'


class InstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.etc = self.root / 'etc/cuenca-dashboard'
        self.etc.mkdir(parents=True)
        for name in ('observer-token', 'viewer-password'):
            (self.etc / name).write_text(name + 'x' * 40 + '\n')
            (self.etc / name).chmod(0o600)
        self.cfg = dict(listen='127.0.0.1:8098', observer_url='https://observer.example.org',
                        observer_token_file=SERVICE_CREDENTIALS + 'observer-token',
                        password_file=SERVICE_CREDENTIALS + 'viewer-password')
        self.write_config(self.cfg)
        self.archive = self.root / 'cuenca-dashboard-0.1.0.pyz'
        self.archive.write_bytes(b'release archive')
        self.digest = hashlib.sha256(b'release archive').hexdigest()
        self.commands = []
        self.waits = []

    def write_config(self, cfg, mode=0o644):
        path = self.etc / 'config.json'
        path.write_text(json.dumps(cfg))
        path.chmod(mode)

    def install(self, **kwargs):
        options = dict(root=self.root, runner=lambda command, **_: self.commands.append(command),
                       wait=lambda *args: self.waits.append(args), require_root=False)
        options.update(kwargs)
        return install.install(self.archive, self.digest, **options)

    def test_installs_an_immutable_release_and_a_hardened_unit(self):
        result = self.install()
        self.assertEqual(result, dict(service='cuenca-dashboard.service', release=self.digest,
                                      listen='127.0.0.1:8098', read_only=True))
        release = self.root / 'opt/cuenca-dashboard/releases' / self.digest / 'cuenca-dashboard.pyz'
        self.assertEqual(release.read_bytes(), b'release archive')
        self.assertEqual(release.stat().st_mode & 0o777, 0o644)
        self.assertEqual(release.parent.stat().st_mode & 0o777, 0o755)
        unit = (self.root / 'etc/systemd/system/cuenca-dashboard.service').read_text()
        archive = '/opt/cuenca-dashboard/releases/' + self.digest + '/cuenca-dashboard.pyz'
        self.assertIn('ExecStart=/usr/bin/python3 -I ' + archive + ' serve --config /etc/cuenca-dashboard/config.json\n', unit)
        self.assertIn('DynamicUser=yes\n', unit)
        self.assertIn('LoadCredential=observer-token:/etc/cuenca-dashboard/observer-token\n', unit)
        self.assertIn('LoadCredential=viewer-password:/etc/cuenca-dashboard/viewer-password\n', unit)
        self.assertIn('CapabilityBoundingSet=\n', unit)
        self.assertEqual(self.commands, [
            ['/usr/bin/python3', '-I', archive, 'check-config', '--config', '/etc/cuenca-dashboard/config.json', '--no-credentials'],
            ['systemctl', 'daemon-reload'],
            ['systemctl', 'enable', 'cuenca-dashboard.service'],
            ['systemctl', 'restart', 'cuenca-dashboard.service'],
            ['systemctl', 'is-active', '--quiet', 'cuenca-dashboard.service']])
        self.assertEqual(self.waits, [('127.0.0.1', 8098, '/healthz', 200), ('127.0.0.1', 8098, '/', 401)])
        # Reinstalling the same release is allowed.
        self.install()

    def test_archive_must_match_the_manifest_digest(self):
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            install.install(self.archive, '0' * 64, root=self.root, require_root=False)
        with self.assertRaisesRegex(ValueError, 'hexadecimal'):
            install.install(self.archive, self.digest.upper(), root=self.root, require_root=False)
        self.assertEqual(self.commands, [])

    def test_existing_release_is_immutable(self):
        release = self.root / 'opt/cuenca-dashboard/releases' / self.digest / 'cuenca-dashboard.pyz'
        release.parent.mkdir(parents=True)
        release.write_bytes(b'tampered')
        with self.assertRaisesRegex(ValueError, 'immutable'):
            self.install()
        self.assertEqual(self.commands, [])

    def test_configuration_must_use_systemd_credentials(self):
        self.write_config(dict(self.cfg, observer_token_file='/etc/cuenca-dashboard/observer-token'))
        with self.assertRaisesRegex(ValueError, 'observer_token_file must be'):
            self.install()
        self.write_config(self.cfg, mode=0o600)
        with self.assertRaisesRegex(ValueError, 'world-readable'):
            self.install()
        self.write_config(self.cfg, mode=0o666)
        with self.assertRaisesRegex(ValueError, 'world-readable'):
            self.install()
        self.assertEqual(self.commands, [])

    def test_credential_sources_must_be_private(self):
        (self.etc / 'viewer-password').chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private'):
            self.install()
        self.assertFalse((self.root / 'opt').exists())

    def test_dry_run_changes_nothing(self):
        (self.etc / 'viewer-password').unlink()
        result = self.install(dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertIn('ExecStart=/usr/bin/python3 -I /opt/cuenca-dashboard/releases/', result['unit'])
        self.assertFalse((self.root / 'opt').exists())
        self.assertFalse((self.root / 'etc/systemd').exists())
        self.assertEqual(self.commands, [])

    def test_installation_requires_root(self):
        if install.os.geteuid() == 0:
            self.skipTest('running as root')
        with self.assertRaisesRegex(ValueError, 'root'):
            install.install(self.archive, self.digest, root=self.root)

    def github_config(self, **changes):
        cfg = dict(auth='github', listen='127.0.0.1:8098', observer_url='https://observer.example.org',
                   observer_token_file=SERVICE_CREDENTIALS + 'observer-token',
                   auth_url='https://controller.example.org', public_origin='https://dashboard.example.org')
        cfg.update(changes)
        return cfg

    def test_github_login_installs_only_the_observer_token(self):
        (self.etc / 'viewer-password').unlink()
        self.write_config(self.github_config())
        result = self.install()
        self.assertTrue(result['read_only'])
        unit = (self.root / 'etc/systemd/system/cuenca-dashboard.service').read_text()
        self.assertIn('LoadCredential=observer-token:/etc/cuenca-dashboard/observer-token\n', unit)
        self.assertNotIn('viewer-password', unit)
        # Without a session cookie, / answers 401 in GitHub login too.
        self.assertEqual(self.waits, [('127.0.0.1', 8098, '/healthz', 200), ('127.0.0.1', 8098, '/', 401)])
        self.assertNotIn('viewer-password', self.install(dry_run=True)['unit'])

    def test_public_home_checks_private_api_separately(self):
        self.write_config(self.github_config(public_results_dir='/srv/results'))
        self.install()
        self.assertEqual([v[2:] for v in self.waits], [('/healthz', 200), ('/', 200), ('/api/queue', 401)])

    def test_github_login_refuses_a_password_and_checks_the_observer_token(self):
        self.write_config(self.github_config(password_file=SERVICE_CREDENTIALS + 'viewer-password'))
        with self.assertRaisesRegex(ValueError, 'password_file'):
            self.install()
        self.write_config(self.github_config(observer_token_file='/etc/cuenca-dashboard/observer-token'))
        with self.assertRaisesRegex(ValueError, 'observer_token_file must be'):
            self.install()
        self.write_config(self.github_config())
        (self.etc / 'observer-token').chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private'):
            self.install()
        self.assertEqual(self.commands, [])

    def test_password_login_still_needs_the_viewer_password(self):
        (self.etc / 'viewer-password').unlink()
        with self.assertRaises(OSError):
            self.install()
        self.assertEqual(self.commands, [])

    def test_unspecified_listener_is_checked_on_loopback(self):
        self.write_config(dict(self.cfg, listen='0.0.0.0:8100', allow_non_loopback=True))
        self.install()
        self.assertEqual(self.waits[0], ('127.0.0.1', 8100, '/healthz', 200))


if __name__ == '__main__':
    unittest.main()
