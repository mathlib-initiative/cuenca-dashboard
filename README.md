# Cuenca dashboard

The Cuenca dashboard shows how a cluster builds Lean projects. Select a request
to read its log. Open the build to see how the head and the other workers
share the work. The dashboard is read-only.

> **Preview.** Cuenca is under active development and is available for
> experimentation and feedback. Commands and configuration may change.

- During a build, compare **Assignments** and assigned slots on the head
  and the other workers. Cuenca counts an assignment when it releases
  the slot. A retry can add another assignment.
- After a build, compare each host's share of **Executed jobs**. Cuenca
  counts one report per worker job.
- Lake can include cache replays in its job count. Both dashboard counts
  exclude replays. The observer does not report a replay count.
- Open **Get cache** on a published build for its output map path and the
  collection command. Successful outputs can be available after a failure.
- Expand **Build details** for the timeline, attempts, transfers and slot
  allocations. Live host status appears only while the attempt runs.
  A patch build also shows the changes against its base commit.

The dashboard reads cluster data through Cuenca's [observer API](docs/observer-api.md)
(`v1`). You can deploy and update it independently of the build services.

## Try the dashboard locally

From a source checkout, run `python3.13 scripts/preview` and open the printed
URL. The preview serves simulated builds on loopback. It needs no credentials
or cluster. Compare the hosts on Algebra, then open Analysis from
**Builds** to see the live counters. Press Ctrl+C to stop the preview.

## Public build results

The [public results page](docs/public-results.md) shows live status for
standalone commit builds of public projects. Select **View build** to compare the
head and anonymous workers by their share of executed jobs. The public page
excludes sessions, patches, logs and host identities. You can use it as the
signed-out home page with **Sign in with GitHub**.

## Trust boundary

Give full dashboard access only to people who may read **all** projects on the cluster.
Viewers can see unpushed source changes, build logs, host names and
resource usage. Keep the dashboard and the observer behind authentication.

The dashboard holds these credentials, and each has one purpose:

- The observer token authenticates the dashboard to the observer. The dashboard
  sends it only to the configured observer origin. The browser never receives it.
- With password login (the default), the viewer password authenticates people
  to the dashboard through HTTP Basic authentication. The user name is
  `viewer`.
- With GitHub login, people sign in through the public auth API of the Cuenca
  controller. The browser keeps the session in an HttpOnly cookie. The dashboard
  never sends the session to the observer. Refer to
  [GitHub login](docs/github-login.md).

Use the dashboard only behind HTTPS.

The dashboard receives no host, worker, storage, or cloud-account credential.
It forwards only five fixed read requests to the observer. It refuses observer
redirects and limits each observer response to 2 MiB. It sends the browser a
re-serialized JSON object, not the observer's headers or raw bytes. The page
renders logs and diffs as text and uses a hash-based content security policy.

## Requirements

- Python 3.11 or later. The application uses only the Python standard library.
- A reachable Cuenca observer with a dedicated dashboard token.
- An HTTPS frontend, for example a reverse proxy on the same host.

## Quick start

Build the release archive and its manifest:

```sh
scripts/build-release --output dist
```

Then install it with one of these methods:

- systemd on a Linux host: `cuenca-dashboard install-systemd`. Refer to
  [Deployment](docs/deployment.md#install-with-systemd).
- A container image built from the [Dockerfile](Dockerfile). Refer to
  [Deployment](docs/deployment.md#run-in-a-container).

Put an HTTPS frontend in front of the listener. Refer to
[HTTPS frontend](docs/deployment.md#https-frontend).

## Configuration

The configuration is one JSON file. The defaults use
`/etc/cuenca-dashboard/config.json`.

| Field | Meaning |
| --- | --- |
| `listen` | IPv4 address and port of the HTTP listener, for example `127.0.0.1:8098`. The port is 1024 or higher. |
| `observer_url` | Origin of the observer: `https://HOST[:PORT]`, or `http://PRIVATE-IP:PORT` on a private network. No path. |
| `observer_token_file` | Absolute path of the observer token file. |
| `auth` | Optional. `password` (the default) or `github`. |
| `password_file` | Password login only. Absolute path of the viewer password file. |
| `auth_url` | GitHub login only. Origin of the controller's public auth API, with the rules of `observer_url`. |
| `public_results_dir` | Optional with GitHub login. Absolute directory of exported public results. See [Public build results](docs/public-results.md). |
| `public_origin` | GitHub login only. The HTTPS origin of the dashboard in the browser, for example `https://dashboard.example.org`. |
| `allow_non_loopback` | Optional. Set `true` to listen on a private or unspecified address, for example in a container. Public addresses are always refused. |
| `client_origin` | Optional HTTPS origin of the Cuenca client API, visible to dashboard viewers. |
| `cache_origins` | Optional map of project IDs to HTTPS download origins. All entries are visible to dashboard viewers. |

Credential files contain at least 32 printable ASCII characters. They must be
private regular files (no group or other access). The systemd credential
directory is the one exception; refer to [Deployment](docs/deployment.md).

Use one of these examples:

- [config.example.json](config.example.json): systemd.
- [config.github.example.json](config.github.example.json): systemd with GitHub
  login.
- [deploy/docker/config.example.json](deploy/docker/config.example.json): a
  container.

### Get a build's cache

To supply a complete command under **Get cache**, add these fields to the
configuration. Use the origin of the artifact download grants for each
project. Include only public connection information, without paths,
credentials or signed URLs.

```json
{
  "client_origin": "https://builds.example.org",
  "cache_origins": {"algebra": "https://objects.example.org"}
}
```

Without these settings the command reads `CUENCA_URL` and
`CUENCA_CACHE_ORIGIN` from the shell. The displayed map path is relative
to the client API. The request owner must authenticate with `cuenca-client`.
Dashboard access alone grants no cache access. The dashboard never fetches
the map or artifacts. See [collecting and restoring a cache](https://github.com/mathlib-initiative/cuenca/blob/main/docs/users/client.md#collecting-results-and-caches).

## Commands

```text
cuenca-dashboard serve           --config PATH
cuenca-dashboard check-config    --config PATH [--no-credentials]
cuenca-dashboard healthcheck     --config PATH [--timeout SECONDS]
cuenca-dashboard install-systemd --archive PYZ --sha256 HEX [--config PATH] [--dry-run]
cuenca-dashboard version
```

The `public-page` command writes the public results page. Refer to
[Public build results](docs/public-results.md#generate-the-page).

Run the release archive as `python3 -I cuenca-dashboard-VERSION.pyz COMMAND`.
In a source checkout, run `PYTHONPATH=src python3 -m cuenca_dashboard COMMAND`.

## HTTP endpoints

| Path | Login | Purpose |
| --- | --- | --- |
| `/` | By default | The request list with times, assignment counts and the selected log. With `public_results_dir`, visitors see public builds before login. |
| `/public/` | No | Public results when enabled, also for signed-in viewers. |
| `/cluster` | Yes | The same page, for the host status |
| `/builds/REQUEST` | Yes | The same page, for one request: state, timeline, attempts, hosts, work by host, cache publication, log, the commit link, and the diff of a patch build |
| `/api/queue` | Yes | Observer `/v1/queue` |
| `/api/cluster` | Yes | Observer `/v1/cluster` |
| `/api/log/REQUEST` | Yes | Observer `/v1/log/REQUEST` |
| `/api/request/REQUEST` | Yes | Observer `/v1/request/REQUEST` |
| `/api/diff/REQUEST` | Yes | Observer `/v1/diff/REQUEST` |
| `/api/session` | Yes | Login mode, GitHub user name when applicable, and configured client and cache origins |
| `/auth/start`, `/auth/logout` | No | GitHub login only, `POST` from the dashboard page. Refer to [GitHub login](docs/github-login.md). |
| `/auth/callback` | No | GitHub login only. GitHub returns the browser here with `GET`. It always answers `303`. |
| `/healthz` | No | Liveness. It does not contact the observer. |

All other paths return 404 after login. Methods other than `GET` return 405,
except the two GitHub sign-in requests. Without a login, `/cluster` and
`/builds/REQUEST` always return 401. The home page also returns 401 unless
you enable public results. With GitHub login, the 401 answer for a page
contains the sign-in button.

## Documentation

- [Cuenca](https://github.com/mathlib-initiative/cuenca) includes the build
  service, the observer, the client and the Lake driver.
- [Deployment and operation](docs/deployment.md)
- [GitHub login](docs/github-login.md)
- [Public build results](docs/public-results.md)
- [Observer API v1 contract](docs/observer-api.md)
- [Development and releases](docs/development.md)

## Development

We aren't accepting pull requests yet.

## License

[Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution.
