"""Serve the read-only Cuenca dashboard through a dedicated observer credential."""
import base64
import hashlib
import hmac
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.resources
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import OBSERVER_API, __version__

NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,53}\Z')
MAX_RESPONSE = 2 * 1024 * 1024
MAX_CONFIG = 64 * 1024
VIEWER = 'viewer'
# Browser login: "password" (HTTP Basic, the default) or "github" (GitHub web
# flow through the public auth API of the Cuenca controller).
AUTH_PASSWORD = 'password'
AUTH_GITHUB = 'github'
BASE_FIELDS = {'listen', 'observer_url', 'observer_token_file'}
MODE_FIELDS = {AUTH_PASSWORD: {'password_file'}, AUTH_GITHUB: {'auth_url', 'public_origin'}}
CREDENTIAL_FIELDS = {AUTH_PASSWORD: ('observer_token_file', 'password_file'), AUTH_GITHUB: ('observer_token_file',)}
OPTIONAL = {'public_results_dir', 'allow_non_loopback', 'auth', 'client_origin', 'cache_origins'}

# Sign-in service contract: the controller's /v1/auth routes (the main Cuenca
# repository, go/docs/AUTH.md). The web flow issues only the dashboard
# scope; the browser cannot choose another scope. The command-line device flow
# is separate, and the dashboard never uses it.
AUTH_SCOPE = 'dashboard'
AUTH_VERSION = 1
AUTH_PROVIDER = 'github'
WEB_START_PATH = '/v1/auth/web/start'
WEB_COMPLETE_PATH = '/v1/auth/web/complete'
SESSION_PATH = '/v1/auth/session'
LOGOUT_PATH = '/v1/auth/logout'
GITHUB_AUTHORIZE = 'https://github.com/login/oauth/authorize?'
# GitHub sends the browser back here with the code and the state in the query.
CALLBACK_PATH = '/auth/callback'
MAX_CALLBACK_TARGET = 2048
LOGIN_COOKIE = '__Host-cuenca-login'
SESSION_COOKIE = '__Host-cuenca-session'
# A validated build ID, so that a build link survives sign-in. Never a path or URL.
RETURN_COOKIE = '__Host-cuenca-return'
# Login IDs and session tokens are opaque. The dashboard accepts only RFC 6265
# cookie-octet characters, so a value never needs quoting.
COOKIE_VALUE = re.compile(r'[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{16,2048}\Z')
# The syntax of the GitHub code and state in the callback query.
OAUTH_VALUE = re.compile(r'[A-Za-z0-9._~-]{1,256}\Z')
USER_ID = re.compile(r'[1-9][0-9]{0,19}\Z')
GITHUB_LOGIN = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}\Z')
MAX_INTERVAL = 60
MAX_LOGIN_SECONDS = 900
MAX_AUTH_RESPONSE = 64 * 1024
MAX_BODY = 1024
AUTH_TIMEOUT = 15
# One request must arrive within this time. It also bounds one write to the browser.
REQUEST_SECONDS = 15
CACHE_SECONDS = 30
CACHE_ENTRIES = 256
MAX_SESSION_COOKIE = 30 * 24 * 3600
AUTH_SERVICE = 'sign-in service'
ROUTES = {'/api/queue': '/' + OBSERVER_API + '/queue', '/api/cluster': '/' + OBSERVER_API + '/cluster'}
# Per-request routes: dashboard prefix, then observer prefix. A request ID follows.
REQUEST_ROUTES = {'/api/log/': '/' + OBSERVER_API + '/log/', '/api/request/': '/' + OBSERVER_API + '/request/',
                  '/api/diff/': '/' + OBSERVER_API + '/diff/'}
# The page answers /builds/REQUEST itself, so that the link survives a reload.
BUILD_PAGE = '/builds/'
# Fixed paths of the same page: the build overview and the host status.
PAGES = ('/', '/cluster')


def request_route(path, routes):
    """Return the mapped prefix plus a valid request ID, or None."""
    for prefix, target in routes.items():
        if path.startswith(prefix) and NAME.fullmatch(path[len(prefix):]):
            return target + path[len(prefix):]
    return None


def secret(path):
    path = Path(path).absolute()
    info = path.stat()
    # systemd presents DynamicUser credentials as root-owned, group-readable
    # files inside the service's protected credential directory.
    credential_directory = os.environ.get('CREDENTIALS_DIRECTORY')
    systemd_readonly = False
    if credential_directory and path.parent == Path(credential_directory):
        directory = path.parent.stat()
        systemd_readonly = (path.parent.resolve() == path.parent
                            and stat.S_ISDIR(directory.st_mode)
                            and directory.st_uid in (0, os.geteuid())
                            and not directory.st_mode & 0o027
                            and info.st_uid in (0, os.geteuid())
                            and stat.S_IMODE(info.st_mode) == 0o440)
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode)
            or (info.st_mode & 0o077 and not systemd_readonly) or info.st_size > 4096):
        raise ValueError('credentials must be private regular files')
    value = path.read_text().strip()
    if len(value) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ValueError('invalid credential')
    return value


def listen_address(value):
    """Return the IPv4 address and port of a configured listener."""
    if not isinstance(value, str):
        raise ValueError('listen must be IPV4:PORT')
    address, separator, port = value.rpartition(':')
    if not separator or not port.isdigit():
        raise ValueError('listen must be IPV4:PORT')
    try:
        address = ipaddress.IPv4Address(address)
    except ValueError:
        raise ValueError('listen must be IPV4:PORT') from None
    if not 1024 <= int(port) <= 65535:
        raise ValueError('listen port must be between 1024 and 65535')
    return address, int(port)


def auth_mode(cfg):
    return cfg.get('auth', AUTH_PASSWORD)


def server_origin(value, key):
    """Check an origin that the dashboard server calls: HTTPS, or HTTP to a private IP."""
    origin = urllib.parse.urlsplit(value)
    try:
        origin.port
    except ValueError:
        raise ValueError(key + ' must be an origin') from None
    if (origin.scheme not in ('http', 'https') or not origin.hostname or origin.username
            or origin.password or origin.query or origin.fragment or origin.path):
        raise ValueError(key + ' must be an origin')
    if origin.scheme == 'http':
        try:
            address = ipaddress.ip_address(origin.hostname)
        except ValueError:
            raise ValueError('HTTP ' + key + ' must use a private IP address') from None
        if not address.is_private or address.is_unspecified:
            raise ValueError('HTTP ' + key + ' must use a private IP address')


def browser_origin(value):
    """Check public_origin: the exact HTTPS origin that browsers send in the Origin header."""
    message = 'public_origin must be a canonical HTTPS origin, for example https://dashboard.example.org'
    origin = urllib.parse.urlsplit(value)
    try:
        port = origin.port
    except ValueError:
        raise ValueError(message) from None
    if (origin.scheme != 'https' or not origin.hostname or origin.username or origin.password
            or origin.path or origin.query or origin.fragment):
        raise ValueError(message)
    if value != 'https://' + origin.hostname + ('' if port in (None, 443) else ':%d' % port):
        raise ValueError(message)


def validate_config(cfg):
    if not isinstance(cfg, dict):
        raise ValueError('invalid dashboard configuration')
    mode = auth_mode(cfg)
    if not isinstance(mode, str) or mode not in MODE_FIELDS:
        raise ValueError('auth must be "password" or "github"')
    if mode == AUTH_GITHUB and 'password_file' in cfg:
        raise ValueError('GitHub login does not use password_file')
    required = BASE_FIELDS | MODE_FIELDS[mode]
    if not required <= set(cfg) or set(cfg) - required - OPTIONAL:
        raise ValueError('invalid dashboard configuration')
    if any(not isinstance(cfg[key], str) for key in required):
        raise ValueError('invalid dashboard configuration')
    if 'public_results_dir' in cfg:
        directory = cfg['public_results_dir']
        if mode != AUTH_GITHUB or not isinstance(directory, str) or not Path(directory).is_absolute():
            raise ValueError('public_results_dir needs GitHub login and an absolute directory')
    allow_non_loopback = cfg.get('allow_non_loopback', False)
    if type(allow_non_loopback) is not bool:
        raise ValueError('allow_non_loopback must be a boolean')
    address, _ = listen_address(cfg['listen'])
    # Browsers send the viewer password or the session cookie on every request.
    # The listener is loopback unless the operator states that the path to the
    # HTTPS frontend is private, for example a container network or an
    # encrypted link.
    if not address.is_loopback:
        if not allow_non_loopback:
            raise ValueError('dashboard must listen on loopback unless allow_non_loopback is true')
        if not (address.is_unspecified or address.is_private):
            raise ValueError('dashboard must not listen on a public address')
    for key in CREDENTIAL_FIELDS[mode]:
        if not Path(cfg[key]).is_absolute():
            raise ValueError(key + ' must be an absolute path')
    server_origin(cfg['observer_url'], 'observer_url')
    # These are public hints for the client's collect command. Never infer
    # a browser-visible URL from an internal service address.
    origins = cfg.get('cache_origins', {})
    if not isinstance(origins, dict) or any(not isinstance(k, str) or not NAME.fullmatch(k) for k in origins):
        raise ValueError('cache_origins must map project names to HTTPS origins')
    for origin in list(origins.values()) + ([cfg['client_origin']] if 'client_origin' in cfg else []):
        if not isinstance(origin, str) or not re.fullmatch(r'https://[a-z0-9.-]+(?::[1-9][0-9]{0,4})?', origin):
            raise ValueError('client and cache origins must be HTTPS origins')
        server_origin(origin, 'client or cache origin')
    if mode == AUTH_GITHUB:
        server_origin(cfg['auth_url'], 'auth_url')
        browser_origin(cfg['public_origin'])
    return cfg


def read_config(path):
    with open(path, 'rb') as stream:
        data = stream.read(MAX_CONFIG + 1)
    if len(data) > MAX_CONFIG:
        raise ValueError('configuration exceeds bound')
    return validate_config(json.loads(data))


def page(name='dashboard.html'):
    return importlib.resources.files(__package__).joinpath(name).read_bytes()


def policy(html):
    """Return a content security policy that allows only the inline blocks of this page."""
    hashes = []
    for kind in ('script', 'style'):
        blocks = re.findall(rb'<' + kind.encode() + rb'>(.*?)</' + kind.encode() + rb'>', html, re.S)
        hashes.append(kind + "-src 'self' " + ' '.join("'sha256-" + base64.b64encode(hashlib.sha256(b).digest()).decode() + "'" for b in blocks))
    return "; ".join(["default-src 'none'", *hashes, "connect-src 'self'", "base-uri 'none'", "frame-ancestors 'none'", "form-action 'none'"])


def cookie(header, name, pattern=COOKIE_VALUE):
    """Return the value of exactly one cookie with this name, or None."""
    found = []
    for part in (header or '').split(';'):
        key, separator, value = part.strip().partition('=')
        if separator and key == name:
            found.append(value)
    if len(found) != 1 or not pattern.fullmatch(found[0]):
        return None
    return found[0]


def authorization_url(value, callback):
    """Whether a sign-in service answer is a GitHub authorization URL that returns to this dashboard."""
    if (not isinstance(value, str) or not value.startswith(GITHUB_AUTHORIZE) or len(value) > MAX_CALLBACK_TARGET
            or '#' in value or any(not 33 <= ord(c) <= 126 for c in value)):
        return False
    query = urllib.parse.parse_qs(value[len(GITHUB_AUTHORIZE):], keep_blank_values=True)
    return query.get('redirect_uri') == [callback]


def set_cookie(name, value, max_age):
    # __Host- cookies are host-only: Secure, Path=/ and no Domain attribute.
    return '%s=%s; Max-Age=%d; Path=/; Secure; HttpOnly; SameSite=Lax' % (name, value, max_age)


def clear_cookie(name):
    return '%s=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax' % name


def versioned(value, state=None):
    """Whether a sign-in service answer is a version 1 object, with this state when one is given."""
    return (isinstance(value, dict) and type(value.get('version')) is int and value['version'] == AUTH_VERSION
            and (state is None or value.get('state') == state))


def interval_of(value):
    """The interval of a sign-in service answer, or None."""
    interval = value.get('interval') if isinstance(value, dict) else None
    return interval if type(interval) is int and 1 <= interval <= MAX_INTERVAL else None


def broker_user(value):
    """The user of a sign-in service answer: a numeric GitHub user ID string and a login name."""
    if not isinstance(value, dict):
        return None
    identity, login = value.get('id'), value.get('login')
    if (not isinstance(identity, str) or not USER_ID.fullmatch(identity)
            or not isinstance(login, str) or not GITHUB_LOGIN.fullmatch(login)):
        return None
    return dict(id=identity, login=login)


SESSION_FIELDS = {'version', 'provider', 'scope', 'owner', 'user', 'projects', 'dashboard', 'expires_at'}


def session_grant(value):
    """Return (user, expiry) when an introspection answer grants the dashboard, else None.

    The dashboard view shows all observer data, so it needs the dashboard scope
    and the explicit observer-wide dashboard grant. Project grants do not count.
    """
    if (not versioned(value) or not SESSION_FIELDS <= set(value) or value['provider'] != AUTH_PROVIDER
            or value['scope'] != AUTH_SCOPE or value['dashboard'] is not True
            or not isinstance(value['owner'], str) or not isinstance(value['projects'], list)):
        return None
    expiry, user = value['expires_at'], broker_user(value['user'])
    if type(expiry) is not int or expiry <= time.time() or user is None:
        return None
    return user, expiry


class AuthUnavailable(Exception):
    """The sign-in service did not give a usable answer."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def observer_get(origin, token, path, opener):
    request = urllib.request.Request(origin + path,
                                     headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/json',
                                              'User-Agent': 'cuenca-dashboard/' + __version__})
    with opener.open(request, timeout=30) as response:
        payload = response.read(MAX_RESPONSE + 1)
    if len(payload) > MAX_RESPONSE:
        raise ValueError('observer response exceeds bound')
    # Never relay arbitrary content or upstream headers into the browser.
    value = json.loads(payload)
    if not isinstance(value, dict):
        raise ValueError('invalid observer response')
    return json.dumps(value, separators=(',', ':')).encode()


class Dashboard:
    def __init__(self, cfg, html=None, opener=None, login_html=None):
        self.cfg = validate_config(cfg)
        self.mode = auth_mode(self.cfg)
        # GitHub returns the browser to this URL. It must equal the controller policy's callback_url.
        self.callback = cfg['public_origin'] + CALLBACK_PATH if self.mode == AUTH_GITHUB else None
        self.token = secret(cfg['observer_token_file'])
        self.authorization = None
        if self.mode == AUTH_PASSWORD:
            password = secret(cfg['password_file'])
            authorization = 'Basic ' + base64.b64encode((VIEWER + ':' + password).encode()).decode()
            self.authorization = hashlib.sha256(authorization.encode()).digest()
        self.html = html if html is not None else page()
        if 'public_results_dir' in cfg:
            self.html = self.html.replace(b'<!--public-nav-->', b'<a href="/public/" id="nav-public">Public builds</a>')
        self.csp = policy(self.html)
        self.login_html = login_html if login_html is not None else page('login.html')
        self.login_csp = policy(self.login_html)
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.available = {'observer': True, AUTH_SERVICE: True}
        self.status_lock = threading.Lock()
        # Positive session answers only: SHA-256 of the session token -> (monotonic deadline, user, expiry).
        self.sessions = {}
        # How many times a session was forgotten. A check that ran meanwhile does not enter the cache.
        self.forgotten = 0
        self.sessions_lock = threading.Lock()

    def authenticated(self, header):
        if self.authorization is None:
            return False
        return hmac.compare_digest(hashlib.sha256(header.encode()).digest(), self.authorization)

    def auth_call(self, method, path, payload=None, bearer=None):
        """Call the sign-in service. Return the status and the JSON object or None."""
        data = None if payload is None else json.dumps(payload, separators=(',', ':')).encode()
        headers = {'Accept': 'application/json', 'User-Agent': 'cuenca-dashboard/' + __version__}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        if bearer is not None:
            headers['Authorization'] = 'Bearer ' + bearer
        request = urllib.request.Request(self.cfg['auth_url'] + path, data=data, method=method, headers=headers)
        try:
            with self.opener.open(request, timeout=AUTH_TIMEOUT) as response:
                status, body = response.status, response.read(MAX_AUTH_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            status, body = exc.code, b''
            if exc.fp is not None:
                try:
                    body = exc.fp.read(MAX_AUTH_RESPONSE + 1)
                finally:
                    exc.close()
        if len(body) > MAX_AUTH_RESPONSE:
            raise ValueError('sign-in service response exceeds bound')
        try:
            value = json.loads(body) if body else None
        except ValueError:
            value = None
        return status, value if isinstance(value, dict) else None

    def auth(self, method, path, payload=None, bearer=None):
        """Call the sign-in service and record its availability. Raise AuthUnavailable on transport errors."""
        try:
            status, value = self.auth_call(method, path, payload, bearer)
        except (OSError, ValueError, HTTPException) as exc:
            self.service_status(AUTH_SERVICE, False, type(exc).__name__)
            raise AuthUnavailable() from None
        if status >= 500 or 300 <= status < 400:
            self.service_status(AUTH_SERVICE, False, 'HTTP ' + str(status))
        else:
            self.service_status(AUTH_SERVICE, True)
        return status, value

    def session(self, token):
        """Return (user, expiry) for a session that may view the dashboard, or None.

        Raise AuthUnavailable when the sign-in service cannot answer: the
        dashboard then fails closed.
        """
        if token is None:
            return None
        key = hashlib.sha256(token.encode()).digest()
        with self.sessions_lock:
            forgotten = self.forgotten
            entry = self.sessions.get(key)
            if entry is not None:
                if entry[0] > time.monotonic() and entry[2] > time.time():
                    return entry[1], entry[2]
                del self.sessions[key]
        status, value = self.auth('GET', SESSION_PATH, bearer=token)
        # 401 is the only "no session" answer. Anything else but a version 1
        # object with status 200 is an outage, and the dashboard fails closed.
        if status == 401:
            return None
        if status != 200 or not versioned(value):
            raise AuthUnavailable()
        grant = session_grant(value)
        if grant is None:
            return None
        user, expiry = grant
        lifetime = min(CACHE_SECONDS, expiry - time.time())
        if lifetime > 0:
            now = time.monotonic()
            with self.sessions_lock:
                if forgotten != self.forgotten:
                    # The answer can be older than a sign-out of this session.
                    return user, expiry
                if len(self.sessions) >= CACHE_ENTRIES:
                    for old in [k for k, e in self.sessions.items() if e[0] <= now]:
                        del self.sessions[old]
                while len(self.sessions) >= CACHE_ENTRIES:
                    del self.sessions[next(iter(self.sessions))]
                self.sessions[key] = (now + lifetime, user, expiry)
        return user, expiry

    def forget(self, token):
        with self.sessions_lock:
            self.forgotten += 1
            self.sessions.pop(hashlib.sha256(token.encode()).digest(), None)

    def fetch(self, path):
        return observer_get(self.cfg['observer_url'], self.token, path, self.opener)

    def service_status(self, service, available, reason=''):
        """Log availability changes of a service, not every failed call. Never log credentials."""
        with self.status_lock:
            if available == self.available[service]:
                return
            self.available[service] = available
        message = service + (' is available' if available else ' is unavailable: ' + reason)
        print('cuenca-dashboard: ' + message, file=sys.stderr, flush=True)

    def observer_status(self, available, reason=''):
        self.service_status('observer', available, reason)


class RequestReader(io.RawIOBase):
    """Read one request from a connection within a total time, however slowly its bytes arrive."""

    def __init__(self, connection, seconds):
        self.connection, self.seconds = connection, seconds
        self.deadline = time.monotonic() + seconds

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('the request took too long')
        self.connection.settimeout(remaining)
        try:
            return self.connection.recv_into(buffer)
        finally:
            self.connection.settimeout(self.seconds)


def handler(app):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            # BaseHTTPRequestHandler closes the connection on a TimeoutError of a read.
            self.rfile.close()
            self.rfile = io.BufferedReader(RequestReader(self.connection, REQUEST_SECONDS))

        def version_string(self):
            return 'cuenca-dashboard'

        def log_message(self, *args):
            pass

        def respond(self, status, payload, content_type='application/json', challenge=False, cookies=(), csp=None, public=False):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            self.send_header('Cache-Control', 'no-store, no-transform' if public else 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', csp or app.csp)
            if challenge:
                self.send_header('WWW-Authenticate', 'Basic realm="Cuenca status", charset="UTF-8"')
            for value in cookies:
                self.send_header('Set-Cookie', value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def answer(self, status, value, cookies=()):
            self.respond(status, json.dumps(value, separators=(',', ':')).encode(), cookies=cookies)

        def json_body(self, keys=frozenset()):
            """Check a sign-in action request. Return its JSON object, or answer the request and return None.

            Only the dashboard's own page may start or end a sign-in: the Origin
            header must equal public_origin, and the body must be a JSON object
            with no keys other than these.
            """
            if self.headers.get('Origin') != app.cfg['public_origin']:
                self.answer(403, dict(error='origin rejected'))
                return None
            content_type = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if content_type != 'application/json':
                self.answer(415, dict(error='application/json required'))
                return None
            length = self.headers.get('Content-Length') or ''
            if not re.fullmatch(r'[0-9]{1,6}', length):
                self.answer(411, dict(error='length required'))
                return None
            if int(length) > MAX_BODY:
                self.answer(413, dict(error='request body exceeds bound'))
                return None
            try:
                value = json.loads(self.rfile.read(int(length)))
            except ValueError:
                value = None
            if not isinstance(value, dict) or set(value) - keys:
                self.answer(400, dict(error='invalid request body'))
                return None
            return value

        def redirect(self, location, cookies=()):
            """Answer 303 with an empty body. The location is a fixed dashboard path."""
            self.send_response(303)
            self.send_header('Location', location)
            self.send_header('Content-Length', '0')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            for value in cookies:
                self.send_header('Set-Cookie', value)
            self.end_headers()

        def retry(self, status, label, value):
            """Answer 429 or 503 with the service's interval when it gives a valid one."""
            result = dict(status=label)
            interval = interval_of(value)
            if interval is not None:
                result['interval'] = interval
            self.answer(status, result)

        def auth_start(self, body):
            """Start a GitHub web login. The page receives only the GitHub authorization URL."""
            build = body.get('build')
            if build is not None and (not isinstance(build, str) or not NAME.fullmatch(build)):
                self.answer(400, dict(error='invalid request body'))
                return
            try:
                status, value = app.auth('POST', WEB_START_PATH, {'version': AUTH_VERSION, 'redirect_uri': app.callback})
            except AuthUnavailable:
                status, value = 503, None
            if status == 429:
                self.retry(429, 'slow_down', value)
                return
            ok = status == 200 and versioned(value, 'pending')
            login_id = value.get('login_id') if ok else None
            url = value.get('authorization_url') if ok else None
            expires_in = value.get('expires_in') if ok else None
            if (not isinstance(login_id, str) or not COOKIE_VALUE.fullmatch(login_id)
                    or not authorization_url(url, app.callback)
                    or type(expires_in) is not int or not 1 <= expires_in <= MAX_LOGIN_SECONDS):
                # Only a 503 of the service carries a retry interval.
                self.retry(503, 'unavailable', value if status == 503 else None)
                return
            # The login ID stays in an HttpOnly cookie; it binds the callback to this browser.
            cookies = [set_cookie(LOGIN_COOKIE, login_id, expires_in),
                       set_cookie(RETURN_COOKIE, build, expires_in) if build else clear_cookie(RETURN_COOKIE)]
            self.answer(200, dict(authorization_url=url), cookies=cookies)

        def auth_callback(self):
            """Finish a GitHub web login. Every answer is a 303 to a clean dashboard URL.

            The query alone completes nothing: the login ID comes from this
            browser's cookie, and the sign-in service checks the state against it.
            """
            header = self.headers.get('Cookie')
            login_id = cookie(header, LOGIN_COOKIE)
            build = cookie(header, RETURN_COOKIE, NAME)
            target = BUILD_PAGE + build if build else '/'
            if login_id is None:
                # Not a login of this browser: leave its cookies and the service alone.
                self.redirect(target + '#signin=failed')
                return
            done = [clear_cookie(LOGIN_COOKIE), clear_cookie(RETURN_COOKIE)]
            outcome, session = self.callback_outcome(login_id)
            if session is None:
                self.redirect(target + '#signin=' + outcome, done)
            else:
                self.redirect(target, [session] + done)

        def callback_outcome(self, login_id):
            """Return ('signed_in', session cookie), or (failure, None) with failure denied, failed or unavailable."""
            if len(self.path) > MAX_CALLBACK_TARGET:
                return 'failed', None
            try:
                query = urllib.parse.parse_qs(self.path.partition('?')[2], keep_blank_values=True, max_num_fields=16)
            except ValueError:
                return 'failed', None
            if 'error' in query:
                # The person refused at GitHub.
                return 'denied', None
            code, state = query.get('code', []), query.get('state', [])
            if len(code) != 1 or len(state) != 1 or not OAUTH_VALUE.fullmatch(code[0]) or not OAUTH_VALUE.fullmatch(state[0]):
                return 'failed', None
            try:
                status, value = app.auth('POST', WEB_COMPLETE_PATH, {'version': AUTH_VERSION, 'login_id': login_id,
                                                                     'state': state[0], 'code': code[0]})
            except AuthUnavailable:
                return 'unavailable', None
            result = value.get('state') if status == 200 and versioned(value) else None
            if result == 'complete':
                return self.establish(value)
            if result in ('denied', 'failed'):
                return result, None
            # 404: an unknown login, a wrong state, or a restarted service.
            return ('failed' if status == 404 else 'unavailable'), None

        def establish(self, value):
            """Check a complete answer and the dashboard grant of its session. Return (outcome, session cookie)."""
            token = value.get('token')
            if (value.get('token_type') != 'Bearer' or not isinstance(token, str) or not COOKIE_VALUE.fullmatch(token)
                    or value.get('scope') != AUTH_SCOPE or type(value.get('expires_at')) is not int
                    or not isinstance(value.get('owner'), str) or broker_user(value.get('user')) is None):
                return 'failed', None
            # Introspect before the cookie is set: the account needs the dashboard grant.
            try:
                grant = app.session(token)
            except AuthUnavailable:
                return 'unavailable', None
            if grant is None:
                self.revoke(token)
                return 'denied', None
            max_age = max(1, min(MAX_SESSION_COOKIE, int(grant[1] - time.time())))
            return 'signed_in', set_cookie(SESSION_COOKIE, token, max_age)

        def revoke(self, token):
            """Log the session out at the sign-in service: POST with the bearer token and no body."""
            app.forget(token)
            try:
                status, value = app.auth('POST', LOGOUT_PATH, bearer=token)
            except AuthUnavailable:
                return False
            finally:
                # Another request can have checked the session before the service ended it.
                app.forget(token)
            return status == 200 and versioned(value, 'logged_out')

        def auth_logout(self, body):
            token = cookie(self.headers.get('Cookie'), SESSION_COOKIE)
            revoked = self.revoke(token) if token is not None else True
            self.answer(200, dict(status='signed_out', revoked=revoked),
                        cookies=[clear_cookie(SESSION_COOKIE), clear_cookie(LOGIN_COOKIE)])

        def public_home(self, signed_in=False):
            from .public import landing
            html, csp = landing(app.cfg['public_results_dir'], app.login_html, signed_in)
            self.respond(200, html, 'text/html; charset=utf-8', csp=csp, public=True)

        def github_session(self, page):
            """Return the session user, or answer the request and return None."""
            try:
                grant = app.session(cookie(self.headers.get('Cookie'), SESSION_COOKIE))
            except AuthUnavailable:
                if page:
                    self.respond(503, b'The sign-in service is unavailable. Reload this page later.\n',
                                 'text/plain; charset=utf-8')
                else:
                    self.respond(503, b'{"error":"sign-in service is unavailable"}')
                return None
            if grant is None:
                if page and self.path in ('/', '/public/') and 'public_results_dir' in app.cfg:
                    self.public_home()
                    return None
                if page:
                    # The login page sends the build ID of a build link to /auth/start, so the link survives sign-in.
                    self.respond(401, app.login_html, 'text/html; charset=utf-8', csp=app.login_csp)
                else:
                    self.respond(401, b'{"error":"authentication required"}')
                return None
            return grant[0]

        def dispatch(self):
            # The liveness check needs no login and never contacts the observer.
            if self.path == '/healthz' and self.command == 'GET':
                self.respond(200, b'{"status":"ok"}')
                return
            page = self.path in PAGES or request_route(self.path, {BUILD_PAGE: ''}) is not None
            user = None
            if app.mode == AUTH_GITHUB:
                if 'public_results_dir' in app.cfg and self.command in ('GET', 'HEAD'):
                    if self.path == '/public':
                        self.redirect('/public/')
                        return
                    if self.path == '/public/':
                        page = True
                    elif self.path.startswith('/public/'):
                        self.answer(404, dict(error='not found'))
                        return
                # GitHub login ignores the Authorization header entirely.
                # The callback is the only route with a query; it needs no session.
                if self.path.partition('?')[0] == CALLBACK_PATH:
                    if self.command != 'GET':
                        self.answer(405, dict(error='use GET'))
                    else:
                        self.auth_callback()
                    return
                actions = {'/auth/start': (self.auth_start, {'build'}), '/auth/logout': (self.auth_logout, set())}
                if self.path in actions:
                    action, keys = actions[self.path]
                    if self.command != 'POST':
                        self.answer(405, dict(error='use POST'))
                    else:
                        body = self.json_body(keys)
                        if body is not None:
                            action(body)
                    return
                user = self.github_session(page and self.command in ('GET', 'HEAD'))
                if user is None:
                    return
            elif not app.authenticated(self.headers.get('Authorization', '')):
                # Password login ignores cookies.
                self.respond(401, b'{"error":"authentication required"}', challenge=True)
                return
            if self.command != 'GET':
                self.respond(405, b'{"error":"read-only service"}')
                return
            if page and self.path == '/public/':
                self.public_home(signed_in=True)
                return
            if page:
                self.respond(200, app.html, 'text/html; charset=utf-8')
                return
            if self.path == '/api/session':
                value = dict(auth=app.mode)
                for key in ('client_origin', 'cache_origins'):
                    if key in app.cfg:
                        value[key] = app.cfg[key]
                if user is not None:
                    value['user'] = dict(login=user['login'])
                self.answer(200, value)
                return
            upstream = ROUTES.get(self.path) or request_route(self.path, REQUEST_ROUTES)
            if upstream is None:
                self.respond(404, b'{"error":"not found"}')
                return
            try:
                payload = app.fetch(upstream)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    app.observer_status(True)
                    self.respond(404, b'{"error":"request is no longer available"}')
                else:
                    # A diff that the observer cannot render now (a large patch,
                    # GitHub unreachable) says nothing about the observer itself.
                    if not self.path.startswith('/api/diff/'):
                        app.observer_status(False, 'HTTP ' + str(exc.code))
                    self.respond(503, b'{"error":"build observer is unavailable"}')
                exc.close()
                return
            except (OSError, ValueError, urllib.error.URLError, HTTPException) as exc:
                app.observer_status(False, type(exc).__name__)
                self.respond(503, b'{"error":"build observer is unavailable"}')
                return
            app.observer_status(True)
            self.respond(200, payload)

        do_GET = dispatch
        do_POST = dispatch
        do_PUT = dispatch
        do_DELETE = dispatch
        do_PATCH = dispatch
        do_HEAD = dispatch
    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(REQUEST_SECONDS)
        return connection, address

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()
