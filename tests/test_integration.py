"""Serve the dashboard against a local observer stub over loopback sockets."""
import base64
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import patch

from cuenca_dashboard import app as dashboard

TOKEN = 'observer-' + 'o' * 40
PASSWORD = 'viewer-' + 'p' * 40


class Observer(BaseHTTPRequestHandler):
    """Minimal observer v1 stub that records the requests it receives."""
    seen = []
    responses = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        Observer.seen.append((self.path, self.headers.get('Authorization')))
        if self.headers.get('Authorization') != 'Bearer ' + TOKEN:
            status, body, headers = 401, b'{"error":"unauthorized"}', {}
        else:
            status, body, headers = Observer.responses.get(self.path, (404, b'{"error":"not found"}', {}))
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Set-Cookie', 'observer=private')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        Observer.seen = []
        Observer.responses = {}
        quiet = patch('sys.stderr', new_callable=io.StringIO)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.observer = ThreadingHTTPServer(('127.0.0.1', 0), Observer)
        serve(self.observer)
        self.addCleanup(self.observer.server_close)
        self.addCleanup(self.observer.shutdown)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        for name, value in (('observer-token', TOKEN), ('viewer-password', PASSWORD)):
            (root / name).write_text(value + '\n')
            (root / name).chmod(0o600)
        cfg = dict(listen='127.0.0.1:8098', observer_url='http://127.0.0.1:%d' % self.observer.server_address[1],
                   observer_token_file=str(root / 'observer-token'), password_file=str(root / 'viewer-password'))
        self.app = dashboard.Dashboard(cfg)
        # Bind an ephemeral port; the configured port only matters to the CLI.
        self.server = dashboard.Server(('127.0.0.1', 0), dashboard.handler(self.app))
        serve(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]

    def test_public_cache_projects_follow_new_commits_and_revocation(self):
        from cuenca_dashboard.cli import main
        cfg = self.app.cfg
        root = Path(cfg['observer_token_file']).parent
        output = root / 'site'
        output.mkdir()
        source = root / 'cache.json'
        def set_public(value):
            source.write_text(json.dumps(dict(projects=dict(example=dict(store='store')),
                                              stores=dict(store=dict(public=value)))))
        def submit(sha):
            item = dict(project='example', repository='https://github.com/example/Algebra', commit=sha,
                        arrival='2026-01-01T03:00:00Z', phase='preparing', state='preparing', outcome=None,
                        standalone_commit=True, patch=False)
            queue = dict(updated_at='2026-01-01T03:01:00Z', requests=[item])
            Observer.responses['/v1/queue'] = (200, json.dumps(queue).encode(), {})
        args = ['public-page', '--directory', str(output), '--cache-config', str(source),
                '--observer-url', cfg['observer_url'], '--observer-token-file', cfg['observer_token_file']]
        set_public(True)
        index = output / 'index.html'
        for sha in ('a' * 40, 'b' * 40):
            submit(sha)
            main(args)
            self.assertIn(sha, index.read_text())
        set_public(False)
        main(args)
        self.assertNotIn('b' * 40, index.read_text())
        self.assertEqual(Observer.seen, [('/v1/queue', 'Bearer ' + TOKEN)] * 3)
        source.write_text('{}')
        with self.assertRaises(SystemExit):
            main(args)
        self.assertIn('unavailable', index.read_text())

    def test_public_page_fetches_only_queue_and_replaces_revoked_or_failed_results(self):
        from cuenca_dashboard.cli import main
        cfg = self.app.cfg
        root = Path(cfg['observer_token_file']).parent
        output = root / 'site'
        output.mkdir()
        rules = root / 'approved.json'
        sha = 'a' * 40
        repo = 'https://github.com/example/Algebra'
        rule = dict(project='algebra', repository=repo, commits=[sha])
        rules.write_text(json.dumps([rule]))
        item = dict(id='private-id', project='algebra', repository=repo, commit=sha,
                    arrival='2026-01-01T03:00:00Z', phase='running', state='running', outcome=None,
                    standalone_commit=True, patch=False, targets=['private-target'])
        queue = dict(updated_at='2026-01-01T03:01:00Z', requests=[item, dict(item, patch=True)])
        Observer.responses['/v1/queue'] = (200, json.dumps(queue).encode(), {})
        args = ['public-page', '--directory', str(output), '--approvals', str(rules),
                '--observer-url', cfg['observer_url'], '--observer-token-file', cfg['observer_token_file']]
        main(args)
        index = output / 'index.html'
        self.assertEqual(list(output.iterdir()), [index])
        self.assertEqual(index.read_text().count(sha), 1)
        self.assertNotIn('private-', index.read_text())
        self.assertNotIn(TOKEN, index.read_text())
        rules.write_text('[]')
        main(args)
        self.assertNotIn(sha, index.read_text())
        rules.write_text(json.dumps([rule]))
        main(args)
        Observer.responses['/v1/queue'] = (302, b'', {'Location': self.base + '/private'})
        with self.assertRaises(SystemExit):
            main(args)
        self.assertIn('unavailable', index.read_text())
        self.assertNotIn(sha, index.read_text())
        self.assertEqual(Observer.seen, [('/v1/queue', 'Bearer ' + TOKEN)] * 4)
        rules.write_text('invalid')
        with self.assertRaises(SystemExit):
            main(args)
        self.assertEqual(len(Observer.seen), 4)

    def get(self, path, password=PASSWORD):
        request = urllib.request.Request(self.base + path)
        if password is not None:
            request.add_header('Authorization', 'Basic ' + base64.b64encode(('viewer:' + password).encode()).decode())
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read(), exc.headers

    def test_browser_login_is_separate_from_the_observer_credential(self):
        self.assertEqual(self.get('/', password=None)[0], 401)
        self.assertEqual(self.get('/', password='wrong' + 'p' * 40)[0], 401)
        # The observer credential does not open the dashboard.
        self.assertEqual(self.get('/', password=TOKEN)[0], 401)
        status, body, headers = self.get('/')
        self.assertEqual(status, 200)
        self.assertNotIn(TOKEN.encode(), body)
        self.assertEqual(Observer.seen, [])
        self.assertEqual(headers['Server'], 'cuenca-dashboard')

    def test_queue_cluster_and_log_use_observer_v1_with_the_bearer_token(self):
        Observer.responses = {
            '/v1/queue': (200, json.dumps(dict(updated_at='2026-11-25T00:00:00+00:00', requests=[])).encode(), {}),
            '/v1/cluster': (200, b'{"updated_at":null,"machines":[]}', {}),
            '/v1/log/build-1': (200, b'{"request_id":"build-1","text":"' + TOKEN.encode() + b'"}', {}),
            '/v1/request/build-1': (200, b'{"updated_at":null,"request":{"id":"build-1","state":"running",'
                                         b'"project":"<b>p</b>","attempts":[]}}', {}),
        }
        status, body, headers = self.get('/api/queue')
        self.assertEqual((status, json.loads(body)['requests']), (200, []))
        self.assertIsNone(headers['Set-Cookie'])
        self.assertEqual(self.get('/api/cluster')[0], 200)
        self.assertEqual(self.get('/api/log/build-1')[0], 200)
        status, body, headers = self.get('/api/request/build-1')
        self.assertEqual((status, json.loads(body)['request']['project']), (200, '<b>p</b>'))
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(Observer.seen, [(path, 'Bearer ' + TOKEN) for path in
                                         ('/v1/queue', '/v1/cluster', '/v1/log/build-1', '/v1/request/build-1')])
        self.assertEqual(self.get('/api/log/missing')[0], 404)
        status, body, _ = self.get('/api/request/expired')
        self.assertEqual((status, body), (404, b'{"error":"request is no longer available"}'))

    def test_request_payloads_pass_unchanged(self):
        attempt = dict(name='build-1-a1', started='2026-11-24T15:00:01Z', ended=None, outcome=None, jobs=None,
                       cleanup=None, placed='2026-11-24T15:00:00Z', seen=None, confirmed=True, build_state=None,
                       failure=None, failure_reason=None, head='head', head_slots=4,
                       workers=[dict(name='worker-01', slots=8), dict(name=None, slots=4)], late_workers=1,
                       cleanup_state=None, cleanup_deferred_hosts=0)
        current = dict(id='build-1', project='rh', commit='a' * 40, targets=['Main'], state='running',
                       arrival='2026-11-24T14:58:00.123456789Z', phase='running', phase_since='2026-11-24T15:00:01Z',
                       waiting=None, outcome=None, ended=None, failure=None, failure_reason=None, retryable=None,
                       cancel_requested=False,
                       preparation=dict(number=1, outcome='succeeded', reason=None, placed='2026-11-24T14:58:00.5Z',
                                        ended='2026-11-24T14:58:00.9Z', reused=True, machine='head'),
                       publication=dict(state=None, problem=False, deferred_at=None, deadline=None,
                                        recovery_required=False),
                       attempts=[attempt])
        for request in (current, dict(current, phase='new-phase', waiting='new-reason', future=dict(x=1))):
            with self.subTest(phase=request.get('phase')):
                value = dict(updated_at='2026-11-24T15:05:00+00:00', request=request)
                Observer.responses = {'/v1/request/build-1': (200, json.dumps(value).encode(), {}),
                                      '/v1/queue': (200, json.dumps(dict(requests=[request])).encode(), {})}
                status, body, _ = self.get('/api/request/build-1')
                self.assertEqual((status, json.loads(body)), (200, value))
                status, body, _ = self.get('/api/queue')
                self.assertEqual((status, json.loads(body)['requests']), (200, [request]))

    def test_patch_diff_passes_unchanged(self):
        diff = dict(updated_at='2026-11-24T15:05:00+00:00', request_id='build-1', base='a' * 40,
                    repository='https://github.com/example-org/rh', base_available=True, omitted_files=0,
                    files=[dict(path='Main.lean', change='modified', mode='0644', note=None,
                                diff='--- a/Main.lean\n+++ b/Main.lean\n@@ -1 +1 @@\n-a\n+</script><b>b</b>')])
        Observer.responses = {'/v1/diff/build-1': (200, json.dumps(diff).encode(), {})}
        status, body, headers = self.get('/api/diff/build-1')
        self.assertEqual((status, json.loads(body), headers['Content-Type']), (200, diff, 'application/json'))
        self.assertIsNone(headers['Set-Cookie'])
        self.assertEqual(Observer.seen[-1], ('/v1/diff/build-1', 'Bearer ' + TOKEN))
        status, body, _ = self.get('/api/diff/plain')
        self.assertEqual((status, body), (404, b'{"error":"request is no longer available"}'))

    def test_progress_and_host_fields_pass_unchanged(self):
        group = dict(workers=1, capacity=4, assigned=2, jobs_done=37)
        progress = dict(observed_at='2026-11-24T15:04:58Z', stale=False, head=group,
                        workers=dict(group, workers=2, capacity=16, jobs_done=410))
        request = dict(id='build-1', state='running', phase='running', attempts=[dict(name='build-1-a1')])
        machine = dict(name='worker-01', state='serving', allocated_slots=8, max_slots=16,
                       observed_at='2026-11-24T15:04:59Z',
                       host=dict(cpus=16, load1=7.25, memory_total_bytes=68719476736, memory_available_bytes=None))
        for value in (dict(progress, head=None), progress, None):
            with self.subTest(progress=value):
                answer = dict(updated_at='2026-11-24T15:05:00Z', request=dict(request, progress=value))
                cluster = dict(updated_at='2026-11-24T15:05:00Z', machines=[machine, dict(machine, host=None)])
                Observer.responses = {'/v1/request/build-1': (200, json.dumps(answer).encode(), {}),
                                      '/v1/cluster': (200, json.dumps(cluster).encode(), {})}
                status, body, _ = self.get('/api/request/build-1')
                self.assertEqual((status, json.loads(body)), (200, answer))
                status, body, _ = self.get('/api/cluster')
                self.assertEqual((status, json.loads(body)), (200, cluster))

    def test_build_page_loads_without_the_observer_and_needs_login(self):
        self.assertEqual(self.get('/builds/build-1', password=None)[0], 401)
        status, body, headers = self.get('/builds/build-1')
        self.assertEqual(status, 200)
        self.assertEqual(body, self.get('/')[1])
        self.assertIn("script-src 'self' 'sha256-", headers['Content-Security-Policy'])
        self.assertEqual(self.get('/builds/..%2fapi%2fqueue')[0], 404)
        self.assertEqual(Observer.seen, [])

    def test_observer_redirects_and_rejections_become_unavailable(self):
        Observer.responses = {'/v1/queue': (302, b'{}', {'Location': '/v1/elsewhere'})}
        self.assertEqual(self.get('/api/queue')[0], 503)
        self.assertEqual([path for path, _ in Observer.seen], ['/v1/queue'])
        self.app.token = 'other-' + 'o' * 40
        status, body, _ = self.get('/api/cluster')
        self.assertEqual((status, body), (503, b'{"error":"build observer is unavailable"}'))

    def test_unavailable_observer_does_not_stop_the_dashboard(self):
        self.observer.shutdown()
        self.observer.server_close()
        self.assertEqual(self.get('/api/queue')[0], 503)
        self.assertEqual(self.get('/healthz', password=None)[0], 200)
        self.assertEqual(self.get('/')[0], 200)


ORIGIN = 'https://dashboard.example.org'
CALLBACK = ORIGIN + '/auth/callback'
LOGIN_ID = 'Lg-' + 'a' * 38 + '_Z'
STATE = 'St-' + 'b' * 38 + '_Z'
CODE = 'gh_code-1'
SESSION = 'cuenca_gh_' + 'S' * 40 + '-_9'
EXPIRES_AT = 4102444800
USER = dict(id='583231', login='octocat')
AUTHORIZE = 'https://github.com/login/oauth/authorize?' + urllib.parse.urlencode(dict(
    client_id='Iv23liEXAMPLE', redirect_uri=CALLBACK, state=STATE, code_challenge='c' * 43, code_challenge_method='S256'))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class SignIn(BaseHTTPRequestHandler):
    """Controller auth API stub with the framing and answers of its /v1/auth route contract."""
    seen = []
    completed = False
    logged_out = False

    def log_message(self, *args):
        pass

    def reply(self, status, value):
        body = json.dumps(dict(value, version=1)).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self, keys):
        """A JSON body as the controller accepts it: exact content type, exact keys and version 1."""
        data = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        value = json.loads(data) if data else None
        if (self.headers.get('Content-Type') != 'application/json' or not isinstance(value, dict)
                or set(value) != keys | {'version'} or value['version'] != 1):
            return None
        return value

    def no_body(self):
        return self.headers.get('Content-Length') in (None, '0') and self.headers.get('Transfer-Encoding') is None

    def bearer(self):
        return self.headers.get('Authorization') == 'Bearer ' + SESSION

    def do_POST(self):
        if self.path == '/v1/auth/logout':
            SignIn.seen.append(('POST', self.path, None, self.headers.get('Authorization')))
            if not self.no_body() or not self.bearer():
                self.reply(401, dict(error='unauthorized'))
                return
            SignIn.logged_out = True
            self.reply(200, dict(state='logged_out'))
            return
        keys = {'/v1/auth/web/start': {'redirect_uri'}, '/v1/auth/web/complete': {'login_id', 'state', 'code'}}.get(self.path)
        value = self.body(keys) if keys else None
        SignIn.seen.append(('POST', self.path, value, self.headers.get('Authorization')))
        if value is None:
            self.reply(400, dict(error='invalid request'))
        elif self.path == '/v1/auth/web/start':
            if value['redirect_uri'] != CALLBACK:
                self.reply(400, dict(error='invalid request'))
            else:
                self.reply(200, dict(state='pending', login_id=LOGIN_ID, expires_in=600, authorization_url=AUTHORIZE))
        elif value['login_id'] != LOGIN_ID or value['state'] != STATE or SignIn.completed:
            # One-shot: a second complete of the same login is unknown.
            self.reply(404, dict(error='unknown login'))
        else:
            SignIn.completed = True
            if value['code'] != CODE:
                self.reply(200, dict(state='failed'))
            else:
                self.reply(200, dict(state='complete', token_type='Bearer', token=SESSION, scope='dashboard',
                                     expires_at=EXPIRES_AT, owner='github:user:583231', user=USER))

    def do_GET(self):
        SignIn.seen.append(('GET', self.path, None, self.headers.get('Authorization')))
        if self.path == '/v1/auth/session' and self.no_body() and self.bearer() and not SignIn.logged_out:
            self.reply(200, dict(provider='github', scope='dashboard', owner='github:user:583231', user=USER,
                                 projects=[], dashboard=True, expires_at=EXPIRES_AT))
        else:
            self.reply(401, dict(error='unauthorized'))


class GitHubIntegrationTests(unittest.TestCase):
    def setUp(self):
        Observer.seen = []
        Observer.responses = {'/v1/queue': (200, b'{"requests":[]}', {})}
        SignIn.seen = []
        SignIn.completed = False
        SignIn.logged_out = False
        quiet = patch('sys.stderr', new_callable=io.StringIO)
        quiet.start()
        self.addCleanup(quiet.stop)
        servers = []
        for stub in (Observer, SignIn):
            server = ThreadingHTTPServer(('127.0.0.1', 0), stub)
            serve(server)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            servers.append(server)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        (root / 'observer-token').write_text(TOKEN + '\n')
        (root / 'observer-token').chmod(0o600)
        cfg = dict(auth='github', listen='127.0.0.1:8098',
                   observer_url='http://127.0.0.1:%d' % servers[0].server_address[1],
                   observer_token_file=str(root / 'observer-token'),
                   auth_url='http://127.0.0.1:%d' % servers[1].server_address[1], public_origin=ORIGIN)
        self.app = dashboard.Dashboard(cfg)
        self.server = dashboard.Server(('127.0.0.1', 0), dashboard.handler(self.app))
        serve(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = 'http://127.0.0.1:%d' % self.server.server_address[1]

    def call(self, path, method='GET', cookie=None, body=None):
        request = urllib.request.Request(self.base + path, method=method, data=body)
        if body is not None:
            request.add_header('Origin', ORIGIN)
            request.add_header('Content-Type', 'application/json')
        if cookie is not None:
            request.add_header('Cookie', cookie)
        try:
            # Keep the callback's 303 visible; the browser would follow it.
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=5) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read(), exc.headers

    def test_web_login_session_and_logout(self):
        status, body, headers = self.call('/builds/build-1')
        self.assertEqual((status, body), (401, self.app.login_html))
        self.assertIsNone(headers['WWW-Authenticate'])
        status, body, headers = self.call('/auth/start', 'POST', body=b'{"build":"build-1"}')
        self.assertEqual((status, json.loads(body)), (200, dict(authorization_url=AUTHORIZE)))
        pending, returned = [value.split(';')[0] for value in headers.get_all('Set-Cookie')]
        self.assertEqual((pending, returned), ('__Host-cuenca-login=' + LOGIN_ID, '__Host-cuenca-return=build-1'))
        # GitHub sends the browser back with the code and the state; the cookies bind it to this login.
        query = '/auth/callback?code=' + CODE + '&state=' + STATE
        status, _, headers = self.call(query)
        self.assertEqual((status, headers['Location'], headers.get_all('Set-Cookie')), (303, '/#signin=failed', None))
        self.assertEqual(SignIn.seen[1:], [])
        status, body, headers = self.call(query, cookie=pending + '; ' + returned)
        self.assertEqual((status, body, headers['Location']), (303, b'', '/builds/build-1'))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        session, *cleared = [value.split(';')[0] for value in headers.get_all('Set-Cookie')]
        self.assertEqual(session, '__Host-cuenca-session=' + SESSION)
        self.assertEqual(cleared, ['__Host-cuenca-login=', '__Host-cuenca-return='])
        # The controller forgets a completed login; a replayed callback gives "failed" and no session.
        status, _, headers = self.call(query, cookie=pending)
        self.assertEqual((status, headers['Location']), (303, '/#signin=failed'))
        self.assertNotIn('__Host-cuenca-session=' + SESSION, ' '.join(headers.get_all('Set-Cookie')))
        status, body, _ = self.call('/builds/build-1', cookie=session)
        self.assertEqual((status, body), (200, self.app.html))
        self.assertEqual(self.call('/api/queue', cookie=session)[0], 200)
        # The observer sees only the dedicated observer token; the sign-in service sees only the web routes.
        self.assertEqual(Observer.seen, [('/v1/queue', 'Bearer ' + TOKEN)])
        self.assertEqual(SignIn.seen[0], ('POST', '/v1/auth/web/start', dict(version=1, redirect_uri=CALLBACK), None))
        self.assertEqual(SignIn.seen[1], ('POST', '/v1/auth/web/complete',
                                          dict(version=1, login_id=LOGIN_ID, state=STATE, code=CODE), None))
        status, body, headers = self.call('/auth/logout', 'POST', cookie=session, body=b'{}')
        self.assertEqual((status, json.loads(body)), (200, dict(status='signed_out', revoked=True)))
        self.assertEqual(len(headers.get_all('Set-Cookie')), 2)
        self.assertIn(('POST', '/v1/auth/logout', None, 'Bearer ' + SESSION), SignIn.seen)
        self.assertTrue(SignIn.logged_out)
        self.assertEqual(self.call('/', cookie=session)[0], 401)

    def test_cross_origin_actions_are_rejected_over_http(self):
        request = urllib.request.Request(self.base + '/auth/start', method='POST', data=b'{}',
                                         headers={'Origin': 'https://other.example.org',
                                                  'Content-Type': 'application/json'})
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=5)
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()
        self.assertEqual(SignIn.seen, [])

    def test_sign_in_service_outage_fails_closed(self):
        self.app.cfg['auth_url'] = 'http://127.0.0.1:9'
        cookie = '__Host-cuenca-session=' + SESSION
        self.assertEqual(self.call('/', cookie=cookie)[0], 503)
        self.assertEqual(self.call('/api/queue', cookie=cookie)[0], 503)
        self.assertEqual(Observer.seen, [])


if __name__ == '__main__':
    unittest.main()
