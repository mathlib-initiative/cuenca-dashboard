"""GitHub login through the public auth API of the Cuenca controller: cookies, scope, origin and failure rules.

The sign-in service bodies and answers below follow the controller's /v1/auth route contract
(go/docs/AUTH.md in the main Cuenca repository) exactly.
"""
import base64
import hashlib
import io
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch
import urllib.parse

from cuenca_dashboard import app as dashboard

ORIGIN = 'https://dashboard.example.org'
CALLBACK = ORIGIN + '/auth/callback'
# Controller formats: 43-character URL-safe login IDs and states, and a cuenca_gh_ session token.
LOGIN_ID = 'Lg-' + 'a' * 38 + '_Z'
STATE = 'St-' + 'b' * 38 + '_Z'
CODE = 'gh_code-1'
SESSION = 'cuenca_gh_' + 'S' * 40 + '-_9'
ATTRIBUTES = '; Path=/; Secure; HttpOnly; SameSite=Lax'
USER = dict(id='583231', login='octocat')
AUTHORIZE = 'https://github.com/login/oauth/authorize?' + urllib.parse.urlencode(dict(
    client_id='Iv23liEXAMPLE', redirect_uri=CALLBACK, state=STATE, code_challenge='c' * 43, code_challenge_method='S256'))


def expiry(seconds=3600):
    return int(time.time()) + seconds


def grant(**changes):
    value = dict(version=1, provider='github', scope='dashboard', owner='github:user:583231', user=dict(USER),
                 projects=[], dashboard=True, expires_at=expiry())
    value.update(changes)
    return 200, value


def complete(**changes):
    value = dict(version=1, state='complete', token_type='Bearer', token=SESSION, scope='dashboard',
                 expires_at=expiry(), owner='github:user:583231', user=dict(USER))
    value.update(changes)
    return 200, value


WEB = (200, dict(version=1, state='pending', login_id=LOGIN_ID, expires_in=600, authorization_url=AUTHORIZE))
LOGGED_OUT = (200, dict(version=1, state='logged_out'))
UNAUTHORIZED = (401, dict(version=1, error='unauthorized'))
UNKNOWN = (404, dict(version=1, error='unknown login'))
LIMITED = (429, dict(version=1, error='too many login requests', interval=12))
OUTAGE = (503, dict(version=1, error='GitHub login is temporarily unavailable', interval=10))


class GitHubLoginTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / 'token').write_text('token' + 'x' * 40)
        (self.root / 'token').chmod(0o600)
        self.cfg = dict(auth='github', listen='127.0.0.1:8098', observer_url='http://127.0.0.1:8099',
                        observer_token_file=str(self.root / 'token'), auth_url='http://127.0.0.1:8097',
                        public_origin=ORIGIN)
        self.app = dashboard.Dashboard(self.cfg)
        self.calls = []
        self.replies = {}
        self.app.auth_call = self.auth_call
        self.observed = []
        self.app.fetch = lambda path: self.observed.append(path) or b'{"requests":[]}'
        self.log = patch('sys.stderr', new_callable=io.StringIO).start()
        self.addCleanup(patch.stopall)

    def auth_call(self, method, path, payload=None, bearer=None):
        self.calls.append((method, path, payload, bearer))
        reply = self.replies[(method, path)]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def request(self, path, method='GET', headers=None, body=b'', app=None):
        cls = dashboard.handler(app or self.app)
        handler = cls.__new__(cls)
        handler.path = path
        handler.command = method
        handler.headers = dict(headers or {})
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        status, sent = [], []
        handler.send_response = status.append
        handler.send_header = lambda key, value: sent.append((key, value))
        handler.end_headers = lambda: None
        handler.dispatch()
        return status[0], handler.wfile.getvalue(), sent

    def post(self, path, cookie=None, origin=ORIGIN, body=b'{}', content_type='application/json'):
        headers = {'Content-Type': content_type, 'Content-Length': str(len(body))}
        if origin is not None:
            headers['Origin'] = origin
        if cookie is not None:
            headers['Cookie'] = cookie
        return self.request(path, 'POST', headers, body)

    def page(self, path='/', cookie=SESSION, **headers):
        if cookie is not None:
            headers['Cookie'] = dashboard.SESSION_COOKIE + '=' + cookie
        return self.request(path, headers=headers)

    def login_cookie(self):
        return dashboard.LOGIN_COOKIE + '=' + LOGIN_ID

    def callback(self, query='code=' + CODE + '&state=' + STATE, cookie=None, reply=None):
        """GET the callback with the login cookie (or another Cookie header; '' for none).

        Return the status, the Location header, the Set-Cookie values and the body.
        """
        if reply is not None:
            self.replies[('POST', '/v1/auth/web/complete')] = reply
        cookie = self.login_cookie() if cookie is None else cookie
        status, body, sent = self.request('/auth/callback?' + query, headers={'Cookie': cookie} if cookie else {})
        self.assertEqual((self.header(sent, 'Cache-Control'), self.header(sent, 'Referrer-Policy')), ('no-store', 'no-referrer'))
        return status, self.header(sent, 'Location'), self.cookies(sent), body

    @staticmethod
    def cookies(sent):
        return [value for key, value in sent if key == 'Set-Cookie']

    @staticmethod
    def header(sent, name):
        values = [value for key, value in sent if key == name]
        return values[0] if values else None

    CLEARED = '__Host-cuenca-login=; Max-Age=0' + ATTRIBUTES
    RETURN_CLEARED = '__Host-cuenca-return=; Max-Age=0' + ATTRIBUTES
    DONE = [CLEARED, RETURN_CLEARED]

    # Pages and API without a session.

    def test_pages_without_a_session_show_the_login_page_and_the_api_returns_json(self):
        for path in ('/', '/cluster', '/builds/build-1'):
            status, body, sent = self.page(path, cookie=None)
            self.assertEqual((status, body), (401, self.app.login_html))
            self.assertEqual(self.header(sent, 'Content-Type'), 'text/html; charset=utf-8')
            self.assertEqual(self.header(sent, 'Content-Security-Policy'), self.app.login_csp)
            self.assertIsNone(self.header(sent, 'WWW-Authenticate'))
        for path in ('/api/queue', '/api/session', '/api/request/build-1', '/invalid'):
            status, body, sent = self.page(path, cookie=None)
            self.assertEqual((status, body), (401, b'{"error":"authentication required"}'))
            self.assertIsNone(self.header(sent, 'WWW-Authenticate'))
        # Without a session cookie the dashboard calls neither the sign-in service nor the observer.
        self.assertEqual((self.calls, self.observed), ([], []))
        self.assertEqual(self.request('/healthz')[0], 200)

    def test_github_login_ignores_basic_authentication(self):
        for value in ('Basic ' + base64.b64encode(b'viewer:' + b'x' * 40).decode(), 'Bearer ' + SESSION):
            status, body, sent = self.page('/', cookie=None, Authorization=value)
            self.assertEqual((status, body), (401, self.app.login_html))
            self.assertIsNone(self.header(sent, 'WWW-Authenticate'))
        self.assertEqual(self.calls, [])

    def test_login_page_policy_covers_its_blocks_and_loads_nothing_external(self):
        html = self.app.login_html
        self.assertEqual((html.count(b'<script'), html.count(b'<style')), (1, 1))
        for kind in (b'script', b'style'):
            block = re.search(b'<' + kind + b'>(.*?)</' + kind + b'>', html, re.S).group(1)
            digest = base64.b64encode(hashlib.sha256(block).digest()).decode()
            self.assertIn(kind.decode() + "-src 'self' 'sha256-" + digest + "'", self.app.login_csp)
        self.assertNotIn('unsafe-inline', self.app.login_csp)
        self.assertIn("connect-src 'self'", self.app.login_csp)
        self.assertIn("form-action 'none'", self.app.login_csp)
        for name in (b'innerHTML', b'outerHTML', b'insertAdjacentHTML', b'document.write', b'eval(', b'<link',
                     b'@import', b'url(', b'src=', b'localStorage', b'sessionStorage', b'document.cookie',
                     b'login_id', b'token', b'location.href', b'/auth/poll', b'user_code'):
            self.assertNotIn(name, html)
        # The only external address is the GitHub authorization prefix that the page checks before it navigates.
        self.assertEqual(re.findall(rb'https?://[^\'"\s<]+', html), [b'https://github.com/login/oauth/authorize?'])
        for text in (b"'/auth/start'", b"'Content-Type':'application/json'", b'location.assign(v.authorization_url)',
                     b'startsWith(GITHUB)', b'history.replaceState', b'build:build[1]'):
            self.assertIn(text, html)

    def test_dashboard_page_offers_sign_out_only_through_a_post(self):
        html = self.app.html.decode()
        self.assertIn('id="signout"', html)
        self.assertIn("fetch('/auth/logout',{method:'POST'", html)
        self.assertIn("fetch('/api/session'", html)
        self.assertNotIn('document.cookie', html)

    def test_public_home_does_not_open_private_routes(self):
        from cuenca_dashboard import public
        self.app.cfg['public_results_dir'] = str(self.root)
        path = self.root / 'index.html'
        path.write_bytes(public.render(dict(updated_at='2026-01-01T00:00:00Z', requests=[]), set()))
        status, body, sent = self.page('/', cookie=None)
        self.assertEqual(status, 200)
        self.assertIn(b'Sign in with GitHub', body)
        self.assertIn(b'No public builds', body)
        self.assertEqual(self.page('/public/', cookie=None)[1], body)
        self.assertEqual(self.page('/public/api/queue', cookie=None)[0], 404)
        self.assertIn(b"fetch('/auth/start'", body)
        self.assertNotIn(b'/api/queue', body)
        self.assertEqual(self.header(sent, 'Cache-Control'), 'no-store, no-transform')
        for block in re.findall(rb'<(?:script|style)>(.*?)</(?:script|style)>', body, re.S):
            digest = base64.b64encode(hashlib.sha256(block).digest()).decode()
            self.assertIn(digest, self.header(sent, 'Content-Security-Policy'))
        for route in ('/api/session', '/api/queue', '/api/request/build-1', '/api/log/build-1',
                      '/api/diff/build-1', '/cluster', '/builds/build-1'):
            self.assertEqual(self.page(route, cookie=None)[0], 401)
        self.assertEqual((self.calls, self.observed), ([], []))
        self.replies[('GET', '/v1/auth/session')] = grant()
        status, body, _ = self.page('/')
        self.assertEqual((status, body), (200, self.app.html))
        status, body, _ = self.page('/public/')
        self.assertEqual(status, 200)
        self.assertIn(b'Full dashboard', body)
        self.assertNotIn(b'Sign in with GitHub', body)
        self.assertNotIn(b'/api/queue', body)
        self.assertIn(b'nav-public', dashboard.Dashboard(self.app.cfg).html)

    def test_stale_export_still_offers_login(self):
        from cuenca_dashboard import public
        import os
        self.app.cfg['public_results_dir'] = str(self.root)
        path = self.root / 'index.html'
        for missing in (True, False):
            if not missing:
                path.write_bytes(public.render(dict(updated_at='2026-01-01T00:00:00Z', requests=[]), set()))
                os.utime(path, (1, 1))
            status, body, _ = self.page('/', cookie=None)
            self.assertEqual(status, 200)
            self.assertIn(b'Sign in with GitHub', body)
            self.assertIn(b'Build results unavailable', body)
            self.assertNotIn(b'No public builds', body)

    # Sign-in start.

    def test_start_sends_the_callback_and_keeps_the_login_id_in_a_cookie(self):
        self.replies[('POST', '/v1/auth/web/start')] = WEB
        status, body, sent = self.post('/auth/start')
        self.assertEqual(status, 200)
        self.assertEqual(self.calls, [('POST', '/v1/auth/web/start', {'version': 1, 'redirect_uri': CALLBACK}, None)])
        # The page receives only the GitHub URL; the login ID stays in an HttpOnly cookie.
        self.assertEqual(json.loads(body), dict(authorization_url=AUTHORIZE))
        self.assertNotIn(LOGIN_ID.encode(), body)
        self.assertEqual(self.cookies(sent), ['__Host-cuenca-login=' + LOGIN_ID + '; Max-Age=600' + ATTRIBUTES,
                                              self.RETURN_CLEARED])
        self.assertNotIn('Domain', self.cookies(sent)[0])
        self.assertEqual(self.header(sent, 'Cache-Control'), 'no-store')
        # A build ID goes to its own cookie, so the callback can return to the build page.
        status, _, sent = self.post('/auth/start', body=b'{"build":"build-1"}')
        self.assertEqual((status, self.cookies(sent)[1]), (200, '__Host-cuenca-return=build-1; Max-Age=600' + ATTRIBUTES))
        # A charset parameter is allowed; the browser cannot choose a scope, a callback or a path.
        self.assertEqual(self.post('/auth/start', content_type='application/json; charset=utf-8')[0], 200)
        for body in (b'{"scope":"cli"}', b'{"redirect_uri":"https://other.example.org/auth/callback"}',
                     b'{"build":"../api/queue"}', b'{"build":"/builds/x"}', b'{"build":"Build"}', b'{"build":1}'):
            self.assertEqual(self.post('/auth/start', body=body)[0], 400, body)
        self.assertEqual(len(self.calls), 3)

    def test_start_needs_every_field_of_the_contract(self):
        other = AUTHORIZE.replace(urllib.parse.quote(CALLBACK, safe=''), urllib.parse.quote('https://other.example.org/auth/callback', safe=''))
        changes = [dict(version=2), dict(version=True), dict(state='complete'), dict(login_id='short'),
                   dict(login_id='x' * 43 + ';Domain=example.org'), dict(expires_in=0), dict(expires_in=901),
                   dict(expires_in='600'), dict(authorization_url='https://github.com/login/device'),
                   dict(authorization_url='https://evil.example.org/login/oauth/authorize?redirect_uri=' + CALLBACK),
                   dict(authorization_url=AUTHORIZE.replace('https:', 'http:')), dict(authorization_url=other),
                   dict(authorization_url=AUTHORIZE + '&redirect_uri=x'), dict(authorization_url=AUTHORIZE + '#x'),
                   dict(authorization_url=AUTHORIZE + '&x=a b'), dict(authorization_url=AUTHORIZE + '&x=' + 'a' * 2048),
                   dict(authorization_url=None)]
        self.assertNotEqual(other, AUTHORIZE)
        for change in changes:
            self.replies[('POST', '/v1/auth/web/start')] = (200, dict(WEB[1], **change))
            status, body, sent = self.post('/auth/start')
            self.assertEqual((status, json.loads(body)), (503, dict(status='unavailable')), change)
            self.assertEqual(self.cookies(sent), [])
        for field in WEB[1]:
            self.replies[('POST', '/v1/auth/web/start')] = (200, {k: v for k, v in WEB[1].items() if k != field})
            self.assertEqual(self.post('/auth/start')[0], 503, field)

    def test_start_passes_the_retry_interval_of_limits_and_outages(self):
        self.replies[('POST', '/v1/auth/web/start')] = LIMITED
        status, body, sent = self.post('/auth/start')
        self.assertEqual((status, json.loads(body), self.cookies(sent)), (429, dict(status='slow_down', interval=12), []))
        self.replies[('POST', '/v1/auth/web/start')] = OUTAGE
        status, body, _ = self.post('/auth/start')
        self.assertEqual((status, json.loads(body)), (503, dict(status='unavailable', interval=10)))
        # A controller without the browser configuration has no web routes; one with another callback gives 400.
        for reply in ((404, dict(version=1, error='not found')), (400, dict(version=1, error='invalid request'))):
            self.replies[('POST', '/v1/auth/web/start')] = reply
            self.assertEqual(self.post('/auth/start')[0], 503)
        self.replies[('POST', '/v1/auth/web/start')] = OSError('refused')
        status, body, _ = self.post('/auth/start')
        self.assertEqual((status, json.loads(body)), (503, dict(status='unavailable')))

    # Request checks of the two actions.

    def test_actions_need_the_exact_origin_json_and_a_small_object_body(self):
        for path in ('/auth/start', '/auth/logout'):
            for origin in (None, 'null', 'https://dashboard.example.org:443', 'http://dashboard.example.org',
                           'https://other.example.org', ORIGIN + '/', 'HTTPS://DASHBOARD.EXAMPLE.ORG'):
                self.assertEqual(self.post(path, origin=origin)[0], 403, (path, origin))
            for content_type in ('text/plain', 'application/x-www-form-urlencoded', 'multipart/form-data', ''):
                self.assertEqual(self.post(path, content_type=content_type)[0], 415)
            self.assertEqual(self.post(path, body=b'{' + b' ' * dashboard.MAX_BODY + b'}')[0], 413)
            for body in (b'[]', b'null', b'not json', b'{"a":1}', b''):
                self.assertEqual(self.post(path, body=body)[0], 400, body)
            headers = {'Origin': ORIGIN, 'Content-Type': 'application/json'}
            self.assertEqual(self.request(path, 'POST', headers, b'{}')[0], 411)
            for method in ('GET', 'HEAD', 'PUT', 'DELETE'):
                self.assertEqual(self.request(path, method, {'Origin': ORIGIN})[0], 405)
        self.assertEqual(self.calls, [])

    def test_other_routes_remain_read_only(self):
        self.replies[('GET', '/v1/auth/session')] = grant()
        for path in ('/', '/api/queue', '/builds/build-1'):
            headers = {'Cookie': dashboard.SESSION_COOKIE + '=' + SESSION, 'Origin': ORIGIN,
                       'Content-Type': 'application/json', 'Content-Length': '2'}
            self.assertEqual(self.request(path, 'POST', headers, b'{}')[0], 405)
        self.assertEqual(self.observed, [])

    # Callback.

    def test_callback_completes_once_and_sets_only_the_session_cookie(self):
        self.replies[('GET', '/v1/auth/session')] = grant()
        status, location, cookies, body = self.callback(cookie='other=1; ' + self.login_cookie(), reply=complete())
        self.assertEqual((status, location, body), (303, '/', b''))
        self.assertEqual(self.calls[0], ('POST', '/v1/auth/web/complete',
                                         {'version': 1, 'login_id': LOGIN_ID, 'state': STATE, 'code': CODE}, None))
        # The new session was introspected with the session token before the cookie was set.
        self.assertEqual(self.calls[1], ('GET', '/v1/auth/session', None, SESSION))
        session, *done = cookies
        match = re.fullmatch(r'__Host-cuenca-session=' + SESSION + r'; Max-Age=(\d+)' + re.escape(ATTRIBUTES), session)
        self.assertIsNotNone(match, session)
        self.assertTrue(3590 <= int(match.group(1)) <= 3600)
        self.assertEqual(done, self.DONE)
        for secret in (SESSION, LOGIN_ID, STATE, CODE):
            self.assertNotIn(secret, location)
            self.assertNotIn(secret, self.log.getvalue())
        self.assertEqual(self.observed, [])
        # A valid build ID in the return cookie brings the person back to the build page.
        returned = self.login_cookie() + '; ' + dashboard.RETURN_COOKIE + '=build-1'
        self.assertEqual(self.callback(cookie=returned)[:2], (303, '/builds/build-1'))
        for value in ('..%2fapi', 'Build', '/x', ''):
            invalid = self.login_cookie() + '; ' + dashboard.RETURN_COOKIE + '=' + value
            self.assertEqual(self.callback(cookie=invalid)[:2], (303, '/'), value)
        # Unknown parameters are ignored.
        self.assertEqual(self.callback('code=' + CODE + '&state=' + STATE + '&extra=1')[:2], (303, '/'))

    def test_callback_without_this_browsers_login_cookie_makes_no_call(self):
        for value in ('', dashboard.LOGIN_COOKIE + '=short', self.login_cookie() + '; ' + self.login_cookie(),
                      dashboard.SESSION_COOKIE + '=' + LOGIN_ID, dashboard.LOGIN_COOKIE + '="' + LOGIN_ID + '"'):
            self.assertEqual(self.callback(cookie=value), (303, '/#signin=failed', [], b''), value)
        self.assertEqual(self.calls, [])

    def test_callback_refuses_bad_queries_and_github_errors_without_a_call(self):
        for query in ('', 'code=' + CODE, 'state=' + STATE, 'code=a&code=b&state=' + STATE,
                      'code=' + CODE + '&state=a&state=b', 'code=a%20b&state=' + STATE, 'code=&state=' + STATE,
                      'code=' + CODE + '&state=%3Cb%3E', 'code=' + 'x' * 2100 + '&state=' + STATE,
                      '&'.join(['a=1'] * 20) + '&code=' + CODE + '&state=' + STATE):
            self.assertEqual(self.callback(query), (303, '/#signin=failed', self.DONE, b''), query[:60])
        # The person refused at GitHub.
        query = 'error=access_denied&error_description=The+user+has+denied&state=' + STATE
        self.assertEqual(self.callback(query), (303, '/#signin=denied', self.DONE, b''))
        self.assertEqual(self.calls, [])

    def test_callback_maps_each_answer_to_a_clean_fragment(self):
        for reply, outcome in (((200, dict(version=1, state='denied')), 'denied'),
                               ((200, dict(version=1, state='failed')), 'failed'), (UNKNOWN, 'failed'),
                               (OUTAGE, 'unavailable'), (LIMITED, 'unavailable'), (OSError('refused'), 'unavailable'),
                               ((500, None), 'unavailable'), ((302, None), 'unavailable'), ((200, None), 'unavailable'),
                               ((200, dict(complete()[1], version=2)), 'unavailable'),
                               ((200, dict(version=1, state='other')), 'unavailable')):
            self.assertEqual(self.callback(reply=reply), (303, '/#signin=' + outcome, self.DONE, b''), reply)

    def test_callback_complete_needs_every_field_of_the_contract(self):
        self.replies[('GET', '/v1/auth/session')] = grant()
        changes = [dict(token_type='bearer'), dict(token='short'), dict(token=SESSION + ';x'), dict(scope='cli'),
                   dict(expires_at=str(expiry())), dict(expires_at=float(expiry())), dict(owner=None),
                   dict(user=dict(id=583231, login='octocat')), dict(user=dict(id='0123', login='octocat')),
                   dict(user=dict(id='583231', login='<b>')), dict(user=None)]
        changes += [{field: None} for field in ('token_type', 'token', 'scope', 'expires_at', 'owner', 'user')]
        for change in changes:
            self.calls.clear()
            self.assertEqual(self.callback(reply=complete(**change)), (303, '/#signin=failed', self.DONE, b''), change)
            # The dashboard neither introspects nor stores a token from a broken answer.
            self.assertEqual(len(self.calls), 1)

    def test_callback_refuses_a_session_without_the_dashboard_grant_and_logs_it_out(self):
        self.replies[('POST', '/v1/auth/logout')] = LOGGED_OUT
        for answer in (grant(dashboard=False), grant(scope='cli', dashboard=False, projects=['rh']),
                       grant(dashboard='true'), UNAUTHORIZED):
            self.calls.clear()
            self.replies[('GET', '/v1/auth/session')] = answer
            self.assertEqual(self.callback(reply=complete()), (303, '/#signin=denied', self.DONE, b''), answer)
            self.assertIn(('POST', '/v1/auth/logout', None, SESSION), self.calls)
        # The controller already ended the login, so an introspection outage needs a new sign-in.
        self.replies[('GET', '/v1/auth/session')] = OUTAGE
        self.assertEqual(self.callback(reply=complete()), (303, '/#signin=unavailable', self.DONE, b''))

    def test_callback_is_get_only_and_the_device_routes_are_gone(self):
        for method in ('POST', 'HEAD', 'PUT'):
            headers = {'Cookie': self.login_cookie(), 'Origin': ORIGIN}
            self.assertEqual(self.request('/auth/callback?code=' + CODE + '&state=' + STATE, method, headers)[0], 405)
        # /auth/poll is an unknown path: without a session 401, with one the read-only 405.
        self.assertEqual(self.post('/auth/poll', cookie=self.login_cookie())[0], 401)
        self.assertEqual(self.calls, [])
        self.replies[('GET', '/v1/auth/session')] = grant()
        self.assertEqual(self.post('/auth/poll', cookie=dashboard.SESSION_COOKIE + '=' + SESSION)[0], 405)
        # Other routes refuse a query.
        for path in ('/?code=x&state=y', '/api/queue?x=1', '/auth/callbackx?code=x&state=y'):
            self.assertEqual(self.page(path)[0], 404, path)
        self.assertEqual(self.observed, [])

    # Sessions.

    def test_session_opens_the_pages_and_never_reaches_the_observer(self):
        self.replies[('GET', '/v1/auth/session')] = grant()
        status, body, sent = self.page('/builds/build-1')
        self.assertEqual((status, body), (200, self.app.html))
        self.assertEqual(self.header(sent, 'Content-Security-Policy'), self.app.csp)
        status, body, _ = self.page('/api/session')
        self.assertEqual((status, json.loads(body)), (200, dict(auth='github', user=dict(login='octocat'))))
        del self.app.fetch
        seen = []

        class Opener:
            def open(inner, request, timeout):
                seen.append((request.full_url, dict(request.header_items())))
                return io.BytesIO(b'{"requests":[]}')
        self.app.opener = Opener()
        self.assertEqual(self.page('/api/queue')[0], 200)
        self.assertEqual(seen[0][0], 'http://127.0.0.1:8099/v1/queue')
        self.assertEqual(seen[0][1]['Authorization'], 'Bearer token' + 'x' * 40)
        self.assertNotIn(SESSION, json.dumps(seen))

    def test_positive_answers_are_cached_by_token_hash_for_at_most_30_seconds(self):
        self.replies[('GET', '/v1/auth/session')] = grant()
        clock = [1000.0]
        with patch.object(dashboard.time, 'monotonic', lambda: clock[0]):
            for _ in range(3):
                self.assertEqual(self.page('/')[0], 200)
            self.assertEqual(len(self.calls), 1)
            clock[0] += 29
            self.assertEqual(self.page('/')[0], 200)
            self.assertEqual(len(self.calls), 1)
            clock[0] += 2
            self.assertEqual(self.page('/')[0], 200)
            self.assertEqual(len(self.calls), 2)
        self.assertEqual(list(self.app.sessions), [hashlib.sha256(SESSION.encode()).digest()])
        # A session that ends sooner is cached only until it ends.
        self.app.sessions.clear()
        self.replies[('GET', '/v1/auth/session')] = grant(expires_at=expiry(5))
        self.page('/')
        deadline = next(iter(self.app.sessions.values()))[0]
        self.assertLessEqual(deadline - dashboard.time.monotonic(), 5)

    def test_negative_answers_are_not_cached_and_the_cache_is_bounded(self):
        self.replies[('GET', '/v1/auth/session')] = UNAUTHORIZED
        for _ in range(2):
            self.assertEqual(self.page('/')[0], 401)
        self.assertEqual((len(self.calls), self.app.sessions), (2, {}))
        self.replies[('GET', '/v1/auth/session')] = grant()
        with patch.object(dashboard, 'CACHE_ENTRIES', 3):
            for index in range(6):
                self.assertEqual(self.page('/', cookie=SESSION + str(index))[0], 200)
            self.assertEqual(len(self.app.sessions), 3)

    def test_sessions_without_a_valid_dashboard_grant_are_refused(self):
        answers = [grant(scope='cli'), grant(dashboard=False), grant(dashboard='true'), grant(provider='other'),
                   grant(expires_at=expiry(-5)), grant(expires_at=str(expiry())), grant(expires_at=float(expiry())),
                   grant(user=dict(id=583231, login='octocat')), grant(user=dict(id='x1', login='octocat')),
                   grant(user=None), grant(owner=None), grant(projects=None), UNAUTHORIZED]
        answers += [(200, {k: v for k, v in grant()[1].items() if k != field})
                    for field in ('provider', 'scope', 'owner', 'user', 'projects', 'dashboard', 'expires_at')]
        for answer in answers:
            self.replies[('GET', '/v1/auth/session')] = answer
            status, body, _ = self.page('/')
            self.assertEqual((status, body), (401, self.app.login_html), answer)
        self.assertEqual(self.app.sessions, {})

    def test_sign_in_service_outage_fails_closed(self):
        for reply in (OSError('refused'), OUTAGE, (500, None), (404, dict(version=1, error='not found')),
                      (200, None), (200, dict(grant()[1], version=2)), (302, None)):
            self.app.sessions.clear()
            self.replies[('GET', '/v1/auth/session')] = reply
            status, body, sent = self.page('/')
            self.assertEqual((status, self.header(sent, 'Content-Type')), (503, 'text/plain; charset=utf-8'), reply)
            status, body, _ = self.page('/api/queue')
            self.assertEqual((status, body), (503, b'{"error":"sign-in service is unavailable"}'))
        self.assertEqual(self.observed, [])
        self.assertNotIn(SESSION, self.log.getvalue())
        self.assertIn('cuenca-dashboard: sign-in service is unavailable: OSError', self.log.getvalue())

    # Sign-out.

    def test_logout_posts_to_the_service_without_a_body_and_clears_both_cookies(self):
        self.replies[('GET', '/v1/auth/session')] = grant()
        self.replies[('POST', '/v1/auth/logout')] = LOGGED_OUT
        self.assertEqual(self.page('/')[0], 200)
        cookie = dashboard.SESSION_COOKIE + '=' + SESSION
        status, body, sent = self.post('/auth/logout', cookie=cookie)
        self.assertEqual((status, json.loads(body)), (200, dict(status='signed_out', revoked=True)))
        self.assertEqual(self.cookies(sent), ['__Host-cuenca-session=; Max-Age=0' + ATTRIBUTES, self.CLEARED])
        self.assertEqual(self.calls[-1], ('POST', '/v1/auth/logout', None, SESSION))
        self.assertEqual(self.app.sessions, {})
        # An outage or an answer outside the contract does not keep the browser signed in.
        for reply in (OSError('refused'), OUTAGE, UNAUTHORIZED, (200, dict(version=1, state='other'))):
            self.replies[('POST', '/v1/auth/logout')] = reply
            status, body, sent = self.post('/auth/logout', cookie=cookie)
            self.assertEqual((status, json.loads(body)['revoked'], len(self.cookies(sent))), (200, False, 2), reply)
            self.assertNotIn(SESSION.encode(), body)
        # Without a session cookie, logout only clears the cookies.
        self.calls.clear()
        self.assertEqual(self.post('/auth/logout')[0], 200)
        self.assertEqual(self.calls, [])

    def test_a_check_that_overlaps_a_sign_out_is_not_cached(self):
        self.replies[('POST', '/v1/auth/logout')] = LOGGED_OUT

        def check(method, path, payload=None, bearer=None):
            if method == 'GET':
                # The service answered before the sign-out; the answer arrives after it.
                self.app.auth_call = self.auth_call
                self.assertEqual(self.post('/auth/logout', cookie=dashboard.SESSION_COOKIE + '=' + SESSION)[0], 200)
                return grant()
            return self.auth_call(method, path, payload, bearer)
        self.app.auth_call = check
        self.page('/')
        self.assertEqual(self.app.sessions, {})
        self.replies[('GET', '/v1/auth/session')] = UNAUTHORIZED
        self.assertEqual(self.page('/')[0], 401)

    # Password login.

    def test_password_login_ignores_cookies_and_has_no_sign_in_actions(self):
        (self.root / 'password').write_text('password' + 'x' * 40)
        (self.root / 'password').chmod(0o600)
        cfg = {k: v for k, v in self.cfg.items() if k not in ('auth', 'auth_url', 'public_origin')}
        app = dashboard.Dashboard(dict(cfg, password_file=str(self.root / 'password')))
        app.auth_call = self.auth_call
        app.fetch = lambda path: b'{}'
        cookie = {'Cookie': dashboard.SESSION_COOKIE + '=' + SESSION}
        status, _, sent = self.request('/', headers=cookie, app=app)
        self.assertEqual(status, 401)
        self.assertIn('Basic realm="Cuenca status"', self.header(sent, 'WWW-Authenticate'))
        basic = {'Authorization': 'Basic ' + base64.b64encode(b'viewer:password' + b'x' * 40).decode()}
        headers = dict(basic, Origin=ORIGIN, **{'Content-Type': 'application/json', 'Content-Length': '2'})
        self.assertEqual(self.request('/auth/start', 'POST', headers, b'{}', app=app)[0], 405)
        # Password login has no callback: it needs the password, then the path is unknown.
        self.assertEqual(self.request('/auth/callback?code=x&state=y', app=app)[0], 401)
        self.assertEqual(self.request('/auth/callback?code=x&state=y', headers=basic, app=app)[0], 404)
        status, body, _ = self.request('/api/session', headers=basic, app=app)
        self.assertEqual((status, json.loads(body)), (200, dict(auth='password')))
        self.assertEqual(self.calls, [])

    # Configuration.

    def test_github_configuration_is_exact(self):
        self.assertEqual(dashboard.validate_config(dict(self.cfg)), self.cfg)
        for key in ('auth_url', 'public_origin', 'observer_token_file'):
            with self.assertRaises(ValueError):
                dashboard.validate_config({k: v for k, v in self.cfg.items() if k != key})
        with self.assertRaisesRegex(ValueError, 'password_file'):
            dashboard.validate_config(dict(self.cfg, password_file=str(self.root / 'password')))
        for mode in ('GitHub', 'oauth', None, ['github']):
            with self.assertRaisesRegex(ValueError, 'auth must be'):
                dashboard.validate_config(dict(self.cfg, auth=mode))
        for origin in ('http://dashboard.example.org', 'https://Dashboard.example.org', 'https://dashboard.example.org/',
                       'https://dashboard.example.org:443', 'https://user@dashboard.example.org',
                       'https://dashboard.example.org?x=1', 'https://dashboard.example.org/#', 'dashboard.example.org',
                       'https://dashboard.example.org:99999', 42):
            with self.assertRaises(ValueError, msg=origin):
                dashboard.validate_config(dict(self.cfg, public_origin=origin))
        dashboard.validate_config(dict(self.cfg, public_origin='https://dashboard.example.org:8443'))
        for url in ('http://controller.example.org', 'http://8.8.8.8:8443', 'https://controller.example.org/v1',
                    'https://user:x@controller.example.org', 'http://0.0.0.0:8443'):
            with self.assertRaises(ValueError, msg=url):
                dashboard.validate_config(dict(self.cfg, auth_url=url))
        for url in ('https://controller.example.org', 'http://10.0.0.2:8443', 'http://127.0.0.1:8097'):
            dashboard.validate_config(dict(self.cfg, auth_url=url))
        # Password login is the default, and the configuration may name it.
        password = {k: v for k, v in self.cfg.items() if k not in ('auth', 'auth_url', 'public_origin')}
        password['password_file'] = '/run/credentials/x/viewer-password'
        dashboard.validate_config(dict(password))
        dashboard.validate_config(dict(password, auth='password'))
        for key in ('auth_url', 'public_origin'):
            with self.assertRaises(ValueError):
                dashboard.validate_config(dict(password, **{key: self.cfg[key]}))

    def test_example_configuration_uses_github_login(self):
        root = Path(__file__).resolve().parents[1]
        cfg = dashboard.read_config(root / 'config.github.example.json')
        self.assertEqual((cfg['auth'], 'password_file' in cfg), ('github', False))


if __name__ == '__main__':
    unittest.main()
