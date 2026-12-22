"""Release archive, command-line entry points and repository boundaries."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = 'src/cuenca_dashboard'
# Fixture repositories ignore the user's Git configuration and identity.
GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1',
               GIT_AUTHOR_NAME='Fixture', GIT_AUTHOR_EMAIL='fixture@example.invalid',
               GIT_COMMITTER_NAME='Fixture', GIT_COMMITTER_EMAIL='fixture@example.invalid')


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


def copy_source(target):
    """Copy the release script and the package into a new directory."""
    (target / 'scripts').mkdir(parents=True)
    shutil.copy2(ROOT / 'scripts/build-release', target / 'scripts/build-release')
    (target / PACKAGE).mkdir(parents=True)
    for path in (ROOT / PACKAGE).iterdir():
        if path.is_file() and path.suffix in ('.py', '.html'):
            shutil.copy2(path, target / PACKAGE / path.name)
    return target


def fixture(target):
    """Create a Git repository with one commit of the current source."""
    copy_source(target)
    git(target, 'init', '-q', '-b', 'main')
    git(target, 'add', '-A')
    git(target, 'commit', '-q', '-m', 'Fixture')
    return target, git(target, 'rev-parse', 'HEAD')


def build(repo, output, *args):
    return subprocess.run([sys.executable, '-I', str(repo / 'scripts/build-release'), '--output', str(output), *args],
                          capture_output=True, text=True, env=GIT_ENV)


def built(output):
    manifest = json.loads(next(output.glob('*.manifest.json')).read_text())
    archive = output / manifest['artifacts'][0]['name']
    return manifest, archive.read_bytes(), zipfile.ZipFile(archive)


class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name).resolve()
        cls.repo, cls.revision = fixture(cls.root / 'repo')
        cls.outputs = []
        for name in ('first', 'second'):
            result = build(cls.repo, cls.root / name, '--source-revision', cls.revision)
            assert result.returncode == 0, result.stderr
            cls.outputs.append(cls.root / name)
        cls.manifest, _, _ = built(cls.outputs[0])
        cls.archive = cls.outputs[0] / cls.manifest['artifacts'][0]['name']

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def run_archive(self, *args, **kwargs):
        return subprocess.run([sys.executable, '-I', str(self.archive), *args], capture_output=True, text=True,
                              timeout=30, **kwargs)

    def test_release_is_reproducible_and_described_by_its_manifest(self):
        first, second = (sorted(p.read_bytes() for p in out.iterdir()) for out in self.outputs)
        self.assertEqual(first, second)
        content = self.archive.read_bytes()
        artifact = self.manifest['artifacts'][0]
        self.assertEqual(artifact['sha256'], hashlib.sha256(content).hexdigest())
        self.assertEqual(artifact['size'], len(content))
        self.assertEqual((self.manifest['name'], self.manifest['observer_api'], self.manifest['source_revision']),
                         ('cuenca-dashboard', 'v1', self.revision))
        packaged = sorted(p.name for p in (ROOT / PACKAGE).iterdir() if p.suffix in ('.py', '.html'))
        self.assertEqual(sorted(zipfile.ZipFile(self.archive).namelist()),
                         ['__main__.py'] + ['cuenca_dashboard/' + name for name in packaged])

    def test_archive_runs_with_an_isolated_interpreter(self):
        result = self.run_archive('version')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['observer_api'], 'v1')

    def write_site(self, port):
        site = Path(tempfile.mkdtemp(dir=self.root))
        for name in ('observer-token', 'viewer-password'):
            (site / name).write_text(name + 'x' * 40)
            (site / name).chmod(0o600)
        config = site / 'config.json'
        config.write_text(json.dumps(dict(listen='127.0.0.1:%d' % port, observer_url='http://127.0.0.1:9',
                                          observer_token_file=str(site / 'observer-token'),
                                          password_file=str(site / 'viewer-password'))))
        return site, config

    def test_check_config_reports_invalid_input_without_a_traceback(self):
        site, config = self.write_site(8098)
        result = self.run_archive('check-config', '--config', str(config))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(valid=True, credentials_checked=True))
        (site / 'viewer-password').chmod(0o644)
        result = self.run_archive('check-config', '--config', str(config))
        self.assertEqual(result.returncode, 1)
        self.assertIn('credentials must be private', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        self.assertEqual(self.run_archive('check-config', '--config', str(config), '--no-credentials').returncode, 0)

    def test_serve_healthcheck_and_terminate(self):
        port = free_port()
        _, config = self.write_site(port)
        self.assertNotEqual(self.run_archive('healthcheck', '--config', str(config), '--timeout', '1').returncode, 0)
        process = subprocess.Popen([sys.executable, '-I', str(self.archive), 'serve', '--config', str(config)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while self.run_archive('healthcheck', '--config', str(config), '--timeout', '1').returncode:
                self.assertLess(time.monotonic(), deadline, 'dashboard did not start')
                time.sleep(0.2)
            request = urllib.request.Request('http://127.0.0.1:%d/' % port)
            request.add_header('Authorization', 'Basic ' + base64.b64encode(b'viewer:viewer-password' + b'x' * 40).decode())
            with urllib.request.urlopen(request, timeout=5) as response:
                self.assertEqual(response.read(), (self.repo / PACKAGE / 'dashboard.html').read_bytes())
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen('http://127.0.0.1:%d/api/queue' % port, timeout=5)
            self.assertEqual(caught.exception.code, 401)
            caught.exception.close()
        finally:
            process.send_signal(signal.SIGTERM)
            _, stderr = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertIn(b'listens on 127.0.0.1:%d' % port, stderr)


class SourceProvenanceTests(unittest.TestCase):
    """A recorded source revision names exactly the content of the archive."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo, self.revision = fixture(self.root / 'repo')
        result = build(self.repo, self.root / 'reference', '--source-revision', self.revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.manifest, self.content, _ = built(self.root / 'reference')

    def change_working_tree(self):
        with open(self.repo / PACKAGE / 'app.py', 'a') as stream:
            stream.write('# working-tree change\n')
        (self.repo / PACKAGE / 'untracked.py').write_text('# untracked file\n')

    def test_explicit_revision_ignores_the_working_tree(self):
        self.change_working_tree()
        result = build(self.repo, self.root / 'out', '--source-revision', self.revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest, content, bundle = built(self.root / 'out')
        self.assertEqual((manifest['source_revision'], content), (self.revision, self.content))
        self.assertNotIn(b'working-tree change', bundle.read('cuenca_dashboard/app.py'))
        self.assertNotIn('cuenca_dashboard/untracked.py', bundle.namelist())

    def test_explicit_revision_builds_an_older_commit(self):
        (self.repo / PACKAGE / 'app.py').write_text((self.repo / PACKAGE / 'app.py').read_text() + '# second commit\n')
        git(self.repo, 'commit', '-q', '-am', 'Second')
        result = build(self.repo, self.root / 'old', '--source-revision', self.revision)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(built(self.root / 'old')[1], self.content)
        head = git(self.repo, 'rev-parse', 'HEAD')
        self.assertEqual(build(self.repo, self.root / 'new', '--source-revision', head).returncode, 0)
        _, content, bundle = built(self.root / 'new')
        self.assertNotEqual(content, self.content)
        self.assertIn(b'# second commit', bundle.read('cuenca_dashboard/app.py'))

    def test_clean_head_builds_the_tracked_content(self):
        (self.repo / PACKAGE / 'untracked.py').write_text('# untracked file\n')
        result = build(self.repo, self.root / 'out')
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest, content, _ = built(self.root / 'out')
        self.assertEqual((manifest['source_revision'], content), (self.revision, self.content))
        self.assertNotIn('development build', result.stderr)

    def test_changed_working_tree_is_an_unlabeled_development_build(self):
        self.change_working_tree()
        result = build(self.repo, self.root / 'out')
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest, _, bundle = built(self.root / 'out')
        self.assertIsNone(manifest['source_revision'])
        self.assertIn(b'working-tree change', bundle.read('cuenca_dashboard/app.py'))
        self.assertIn('development build', result.stderr)

    def test_source_revision_must_be_a_full_commit_of_this_repository(self):
        tree = git(self.repo, 'rev-parse', self.revision + '^{tree}')
        blob = git(self.repo, 'rev-parse', self.revision + ':' + PACKAGE + '/app.py')
        for revision in ('main', 'HEAD', self.revision[:12], self.revision.upper(), tree, blob, 'f' * 40,
                         '-' + 'f' * 39):
            output = self.root / 'rejected'
            result = build(self.repo, output, '--source-revision', revision)
            self.assertNotEqual(result.returncode, 0, revision)
            self.assertNotIn('Traceback', result.stderr)
            self.assertFalse(output.exists(), revision)

    def test_export_attributes_cannot_change_the_archived_source(self):
        app = self.repo / PACKAGE / 'app.py'
        cases = (('src/cuenca_dashboard/app.py export-subst\n', '# $Format:%H$\n'),
                 ('src/cuenca_dashboard/install.py export-ignore\n', ''))
        for attributes, addition in cases:
            (self.repo / '.gitattributes').write_text(attributes)
            app.write_text(app.read_text() + addition)
            git(self.repo, 'add', '-A')
            git(self.repo, 'commit', '-q', '-m', 'Attributes')
            output = self.root / 'attributes'
            result = build(self.repo, output, '--source-revision', git(self.repo, 'rev-parse', 'HEAD'))
            self.assertNotEqual(result.returncode, 0, attributes)
            self.assertIn('differ', result.stderr)
            self.assertFalse(output.exists())

    def test_enclosing_or_missing_checkout_records_no_revision(self):
        nested = copy_source(self.repo / 'nested')
        plain = copy_source(self.root / 'plain')
        for directory in (nested, plain):
            result = build(directory, directory / 'out')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIsNone(built(directory / 'out')[0]['source_revision'])
            result = build(directory, directory / 'rejected', '--source-revision', self.revision)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Git checkout of this repository', result.stderr)


class BoundaryTests(unittest.TestCase):
    """The dashboard repository carries no provider, fleet, or production-host coupling."""
    FORBIDDEN = re.compile(r'hetzner|hcloud|cloudflare|cloudflared|fleet|distbuild|mathlib\.org|opentofu', re.I)

    def deployable_files(self):
        for base in ('src', 'scripts', 'deploy'):
            yield from (p for p in (ROOT / base).rglob('*') if p.is_file() and '__pycache__' not in p.parts)
        yield from (ROOT / name for name in ('Dockerfile', '.dockerignore', 'config.example.json'))

    def test_deployable_files_have_no_provider_or_production_names(self):
        for path in self.deployable_files():
            self.assertIsNone(self.FORBIDDEN.search(path.read_text()), path)

    def test_compose_example_uses_current_version(self):
        from cuenca_dashboard import __version__
        compose = (ROOT / 'deploy/docker/compose.example.yaml').read_text()
        self.assertIn(f'image: cuenca-dashboard:{__version__}', [line.strip() for line in compose.splitlines()])

    def test_no_import_path_manipulation(self):
        for path in list((ROOT / 'src').rglob('*.py')) + list((ROOT / 'tests').rglob('*.py')):
            text = path.read_text()
            self.assertNotIn('sys.path' + '.insert', text, path)
            self.assertNotIn('sys.path' + '.append', text, path)

    def test_runtime_uses_only_the_standard_library(self):
        allowed = set(sys.stdlib_module_names) | {'cuenca_dashboard'}
        for path in (ROOT / 'src').rglob('*.py'):
            for name in re.findall(r'^\s*(?:import|from)\s+([a-zA-Z_][\w]*)', path.read_text(), re.M):
                self.assertIn(name, allowed, path)


if __name__ == '__main__':
    os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')
    unittest.main()
