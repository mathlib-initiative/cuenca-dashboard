# GitHub login

The dashboard has two login modes:

- `password` is the default. People sign in with HTTP Basic authentication,
  the user name `viewer` and the viewer password.
- `github` uses the GitHub web flow through the public auth API of the Cuenca
  controller. The browser goes to GitHub and comes back to the dashboard. People
  sign in with their GitHub account. The dashboard holds no viewer password,
  no GitHub client secret and no GitHub token.

Each mode ignores the credentials of the other mode. In `github` mode, the
dashboard ignores the `Authorization` header. In `password` mode, it ignores
cookies.

## Trust boundary

The dashboard keeps the dedicated observer token on the server, in both modes.
The observer receives only that token. The dashboard never sends a session
token to the observer.

The controller issues the session. The web flow issues only the `dashboard`
scope, and the dashboard refuses a session with a different scope. The browser
cannot select the scope. A dashboard session cannot
submit, cancel or change a build, because the controller refuses the `dashboard`
scope for build actions.

The dashboard shows all data of the observer: every project, every request
and every log. For this reason, it accepts a session only when the controller
reports the observer-wide dashboard grant (`"dashboard": true`). A grant for
some projects does not open the dashboard.

## Configuration of the dashboard

Use [config.github.example.json](../config.github.example.json):

```json
{
  "auth": "github",
  "listen": "127.0.0.1:8098",
  "observer_url": "https://observer.example.org",
  "observer_token_file": "/run/credentials/cuenca-dashboard.service/observer-token",
  "auth_url": "https://controller.example.org",
  "public_origin": "https://dashboard.example.org"
}
```

| Field | Meaning |
| --- | --- |
| `auth` | `github`. Omit the field or set `password` for password login. |
| `auth_url` | Origin of the controller's public auth API, as the dashboard server reaches it. The rules of `observer_url` apply: `https://HOST[:PORT]`, or `http://PRIVATE-IP:PORT`. No path. |
| `public_origin` | The HTTPS origin that browsers use for the dashboard, in canonical form: lowercase host, no path, and no port 443. The dashboard compares it with the `Origin` header of each sign-in request. The GitHub callback URL is `public_origin` plus `/auth/callback`. |

A `github` configuration must not contain `password_file`. A `password`
configuration must not contain `auth_url` or `public_origin`. Use one
configuration for each cluster. The software contains no fixed host name.

The systemd installer loads only the observer token in `github` mode. Do not
create `/etc/cuenca-dashboard/viewer-password`. In a container, remove the
`viewer-password` secret from the Compose file.

## Configuration of the controller

Follow the [Cuenca operator guide](https://github.com/mathlib-initiative/cuenca/blob/main/docs/operators/github-login.md)
to configure the GitHub App. In the cluster's `policy.json`, set these
fields under `access`.

1. `github_login`, with the client ID of the cluster's
   GitHub App, an existing policy principal and the session lifetime in seconds.
2. `observer`. Without it, the controller does not offer the
   `dashboard` scope.
3. One entry in `users` for each person, keyed by the numeric GitHub user ID.
   The controller never authorizes by login name, because a login name can
   change.
4. `"dashboard": true` on each user that may view the dashboard. This grant
   lets the person see all observer data of the cluster. The `projects` list
   does not give dashboard access and does not filter the dashboard.
5. `browser` in `github_login`, with the callback URL of this dashboard. The
   GitHub App needs the same callback URL and a client secret.

```json
"github_login": {
  "client_id": "Iv23liEXAMPLE",
  "principal": "ci",
  "session_seconds": 43200,
  "users": {
    "583231": {"projects": [], "dashboard": true}
  },
  "browser": {
    "callback_url": "https://dashboard.example.org/auth/callback"
  }
}
```

Save the GitHub App client secret as `github-client-secret` in the
operator's secrets directory, with mode 0600. Add its name to `secrets.json`.
Commit the configuration and run `apply --full` before enabling GitHub
login on the dashboard. The installer copies the secret to the controller
on the control node. Without `browser`, the controller does not expose the
web login routes.

The controller serves the auth routes on its public listener, next to the
build routes. `auth_url` is the origin through which the dashboard server
reaches that listener.

To find the numeric ID of an account, open
`https://api.github.com/users/LOGIN` and read the `id` field.

## Sign-in flow

1. By default, a request for `/` or `/builds/REQUEST` without a session returns
   status 401 and the login page. If you [enable public results](public-results.md),
   `/` shows public builds with a sign-in button. Private build links
   require sign-in. API requests return status 401 and a JSON error.
2. The person selects "Sign in with GitHub". The page sends `POST /auth/start`
   with the body `{}`, or `{"build":"REQUEST"}` on a build page. The dashboard
   sends `{"version":1,"redirect_uri":"PUBLIC_ORIGIN/auth/callback"}` to
   `POST /v1/auth/web/start` of the controller.
3. The dashboard checks that the answer has a GitHub authorization URL
   (`https://github.com/login/oauth/authorize?`) with this callback. It keeps
   the login ID in the `__Host-cuenca-login` cookie and a valid build ID in the
   `__Host-cuenca-return` cookie. The page receives only the authorization URL
   and opens it.
4. The person approves at GitHub. GitHub sends the browser to
   `GET /auth/callback?code=…&state=…`.
5. Without a valid login cookie, the dashboard does not call the controller. It
   answers `303` with the fragment `#signin=failed` and does not change the
   cookies. A callback link from another browser therefore completes nothing.
6. Otherwise the dashboard sends the login ID from the cookie, and the state and
   the code from the query, to `POST /v1/auth/web/complete`. The controller checks
   the state against the login ID, and exchanges the code once.
7. When the controller reports the state `complete`, the dashboard checks the new
   session with `GET /v1/auth/session`. If the session has the dashboard
   grant, the dashboard puts the session token in the `__Host-cuenca-session`
   cookie. Otherwise, it logs the session out and reports that the sign-in was
   refused.
8. The dashboard answers `303` to `/builds/REQUEST` when the return cookie has a
   valid build ID, else to `/`. It removes the login and return cookies.

Every callback answer is `303` with an empty body. A failure goes to the same
page with the fragment `#signin=denied`, `#signin=failed` or
`#signin=unavailable`. The login page shows the message and removes the
fragment from the address. The code and the state never stay in the address.

Each callback with a valid login cookie ends the sign-in. After a failure, the
person selects "Sign in with GitHub" again. The callback refuses a path and
query longer than 2048 characters together, a missing or repeated `code` or
`state`, and values outside `A-Z a-z 0-9 . _ ~ -`. It ignores other parameters. An `error` parameter means
that the person refused at GitHub.

"Sign out" on the dashboard page sends `POST /auth/logout`. The dashboard
sends `POST /v1/auth/logout` to the controller, with the session as bearer token
and no body. The dashboard removes the session and login cookies, even when the
controller is unavailable.

## Protection rules

- All cookies are `Secure`, `HttpOnly`, `SameSite=Lax` and `Path=/`, without
  a `Domain` attribute. Page scripts cannot read them. The session cookie
  expires with the session. The login and return cookies expire with the
  pending login. `SameSite=Lax` is necessary: the GitHub callback is a
  top-level navigation from another site. Do not change it to `Strict`.
- No session token or login ID appears in an address, a page, a script, a JSON
  body or a log line. The GitHub code and state appear only in the callback
  address, and the dashboard replaces that address at once.
- `POST /auth/start` and `POST /auth/logout` need an `Origin` header equal to
  `public_origin`, the content type `application/json`, and a JSON object body:
  `{}`, or `{"build":"REQUEST"}` for a start. The dashboard refuses bodies
  larger than 1 KiB. A start through `POST` and the `Origin` check stops other
  sites from starting logins. `GET /auth/callback` is the only
  route that accepts a query. All other routes stay read-only.
- Configure the HTTPS frontend to write no access log for `/auth/callback`. The
  proxy examples show how. A leaked code and state cannot complete a sign-in
  without the login cookie of the same browser.
- The dashboard does not follow redirects of the controller or the observer.
- The dashboard keeps a positive session check for at most 30 seconds, and not
  after the session ends. It keeps at most 256 checks, keyed by the SHA-256 of
  the token. It does not keep refusals. A session that ends at the controller
  for another reason, for example a removed grant, can therefore stay usable
  on this dashboard for up to 30 seconds. Sign-out on this dashboard removes
  its check at once.
- When the controller auth API is unavailable, the dashboard refuses access
  with status 503. It writes one log line when the API becomes unavailable and
  one when the API becomes available again.

## Sign-in service contract

The dashboard uses these controller routes. The main Cuenca repository owns the
[authentication API contract](https://github.com/mathlib-initiative/cuenca/blob/main/go/docs/AUTH.md).
Each answer must have `"version": 1` and every field below. The dashboard adds
no default for a missing field. It treats login IDs and session tokens as
opaque values, and accepts only values that are safe in a cookie.

| Request | Answers that the dashboard uses |
| --- | --- |
| `POST /v1/auth/web/start`, body `{"version":1,"redirect_uri":"…/auth/callback"}` | 200 with `state` `pending`: `login_id`, `expires_in` (1 to 900), `authorization_url` (`https://github.com/login/oauth/authorize?…` with this `redirect_uri`). |
| `POST /v1/auth/web/complete`, body `{"version":1,"login_id":"…","state":"…","code":"…"}` | 200 with `state` `complete` (`token_type` `Bearer`, `token`, `scope` `dashboard`, `expires_at` in Unix seconds, `owner`, `user`), `denied` or `failed`. 404: unknown login ID or wrong state. |
| `GET /v1/auth/session`, bearer token, no body | 200: `provider`, `scope`, `owner`, `user`, `projects`, `dashboard`, `expires_at` in Unix seconds. 401: no valid session. |
| `POST /v1/auth/logout`, bearer token, no body | 200 with `state` `logged_out`. |

`user` has `id`, the numeric GitHub user ID as a string, and `login`. A 429
or 503 answer of the controller has an `interval`. Every other answer counts as
an outage of the sign-in service.
