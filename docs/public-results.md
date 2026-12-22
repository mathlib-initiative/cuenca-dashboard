# Public build results

The public page shows the status of public commit builds. It gives visitors no
access to the cluster. Keep the [signed-in dashboard](../README.md#trust-boundary)
private, because it includes source changes and logs.

A private process reads the latest 100 requests from the observer. It writes
one HTML file. The dashboard can use this file as its home page before
sign-in. The list and active builds refresh every 15 seconds. Readers can
follow a commit link to GitHub or select **View build**.

Each detail view shows preparation and build times. While a build runs,
it shows the recorded slot allocation. After the last attempt, it shows
each machine's share of executed jobs and the data it transferred.
The exporter numbers workers within each attempt. Worker 1 in two builds
can refer to different machines. A dash means the observer has no value.

## Choose public projects

Use `--cache-config` with the Cuenca cache service configuration. The
exporter reads the file on each run. It includes a project only if the
project's store sets `public` to the JSON boolean `true`. A missing or
private store excludes the project. The exporter does not open the store
credentials. Give it read access only to the configuration file.

This mode shows every standalone commit build of those projects in the
observer queue. It includes new revisions, preparation failures and
cancellations. A project with a public GitHub repository and a private
cache stays off the page. Cuenca takes the repository URL from controller
policy. It does not check repository visibility with GitHub on each refresh.
Use public stores only for projects whose revisions and build activity
can be public. The page can show a requested SHA even when preparation
cannot fetch it.

### Restrict the page to specific commits

To show a smaller selection, replace `--cache-config FILE` with
`--approvals FILE`. These options are mutually exclusive. In this mode
the list is the sole authority for project and commit visibility.
Check each commit on GitHub without signing in before adding it.

Store the list outside the web root in `approved.json`. Start with `[]`.
Replace the example values below with the project ID, exact repository URL
from the observer and full lowercase commit IDs.

```json
[
  {
    "project": "algebra",
    "repository": "https://github.com/example/Algebra",
    "commits": ["0123456789abcdef0123456789abcdef01234567"]
  }
]
```

An entry approves every standalone build of that revision, including retries,
different target selections and failures. The page shows the project, commit,
status, submission time, elapsed time, executed jobs in the last attempt and
cache publication status. It omits request IDs, target names, logs, errors,
patches, sessions, machine names, IP addresses and current resource use.

The exporter includes a build only if the [observer](observer-api.md) reports
both `standalone_commit: true` and `patch: false`. These fields exclude
session and patch builds.

## Generate the page

Use a private machine with access to the observer. Give the exporter a
private token file. The token can read the whole observer. Create a
dedicated output directory that only the exporter can write. Give the
dashboard read-only access to the output. Treat the exporter as trusted
because its HTML runs on the dashboard origin.

Run the following command with your release archive and observer origin.
Use the same token file permissions as the dashboard.

```sh
python3 -I /opt/cuenca-dashboard.pyz public-page \
  --observer-url https://observer.example.org \
  --observer-token-file /etc/cuenca-results/observer-token \
  --cache-config /etc/cuenca-cache/cache.json \
  --directory /srv/cuenca-results
```

Run it once to check the result. Then schedule it every 15 seconds. For
example, put the command on one `ExecStart=` line in a systemd service
of type `oneshot`. Run the service as a dedicated user. Give a timer of
the same name these settings.

```ini
[Timer]
OnBootSec=10s
OnUnitInactiveSec=15s
AccuracySec=1s

[Install]
WantedBy=timers.target
```

## Use the public home page

With [GitHub login](github-login.md), set `public_results_dir` to the
absolute path of the output directory as the dashboard sees it. Restart
the dashboard. Keep the other authentication settings. A signed-out
visitor sees the public page at `/`. **Sign in with GitHub** opens
the full dashboard for an authorized account. **Public builds** returns
to the public page at `/public/`. Anyone can share a build link while its
request remains in the recent queue. Each link uses a fragment derived
from the project, repository, commit and submission time.

The public page uses only the generated file. It never loads the queue
or host APIs in the browser. The dashboard withholds a missing file or
one older than 90 seconds and keeps sign-in available. Remove
`public_results_dir` and restart to require login on the home page again.
All private APIs and `/builds/REQUEST` require authentication in either mode.

For a standalone site without sign-in, serve only the generated
`index.html` on a separate HTTPS origin. Set `Cache-Control: no-store,
no-transform` and disable directory listings. Keep that server separate
from the observer and private APIs.

## Verify and withdraw

1. Check that only standalone builds of public projects appear. Check
   **Last update** twice to verify the timer.
2. Submit a patch against that revision. Confirm it stays off the page.
   Repeat with a session build.
3. On a test configuration, mark a project's store private. Run the
   exporter and verify that the page drops the project's rows. To hide
   every row without changing the cache, use `--approvals` with an
   empty list and regenerate the page.

The exporter replaces the file atomically. Invalid settings or a failed
observer read produce an unavailable page and a nonzero exit. If the timer
stops or the directory becomes unwritable, the last file remains. Monitor
its age and take the page offline if updates stop. To withdraw it immediately,
disable public access before you stop the timer. Visitors can keep copies
of earlier results.
