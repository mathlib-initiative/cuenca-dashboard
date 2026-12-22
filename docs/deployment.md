# Deployment and operation

This guide installs the dashboard on one host and connects it to a Cuenca
observer. The dashboard does not depend on a cloud provider. Any host with
Python 3.11 or later, or a container runtime, can run it.

## Before you start

You need these items:

1. The release archive `cuenca-dashboard-VERSION.pyz` and its manifest
   `cuenca-dashboard-VERSION.manifest.json`. Take the SHA-256 from the manifest.
2. The observer origin, for example `https://observer.example.org`. The observer
   must be reachable from the dashboard host.
3. A dedicated observer token. The cluster operator configures the same value
   in the observer's token file. Do not reuse a host, worker, controller, or publisher token.
4. For password login, a viewer password, separate from the observer token.
   For GitHub login, the origin of the controller's public auth API and the
   dashboard grant of each person in the controller policy. Refer to
   [GitHub login](github-login.md).
5. A DNS name and a TLS certificate for the HTTPS frontend.

Use the [observer token](https://github.com/mathlib-initiative/cuenca/blob/main/docs/operators/install.md#secrets)
from the cluster's secrets directory. The observer and dashboard must use
the same token. For password login, generate a separate viewer password.
Write it directly to a file. Keep credentials out of command arguments,
shell history and logs.

```sh
umask 077
python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > viewer-password
```

Give the viewer password only to people who may see the queue and logs.

### Observer reachability

Set `observer_url` to one of these forms:

- `https://HOST[:PORT]` when the observer has an HTTPS origin. The dashboard
  verifies the certificate with the system trust store.
- `http://127.0.0.1:PORT` when the dashboard and observer run on the same host.
- `http://PRIVATE-IP:PORT` when the dashboard reaches the observer through a
  private or encrypted network, for example the cluster's WireGuard network.

The dashboard refuses plain HTTP to a host name or a public address. It does
not follow redirects. If a frontend exposes the observer, it should forward only
`GET /v1/queue`, `GET /v1/cluster`, `GET /v1/log/REQUEST`,
`GET /v1/request/REQUEST` and `GET /v1/diff/REQUEST`. Refer to
[Observer API v1](observer-api.md).

Upgrade the observer before the dashboard. Check which routes and fields the
observer supplies for each feature.

- The build page `/builds/REQUEST` needs the route `/v1/request/REQUEST`.
  Without it, the page reports each request as unknown.
- The commit link needs the request field `repository`. Without it, the page
  shows the commit as text.
- The patch diff needs the request field `patch` and the route
  `/v1/diff/REQUEST`. Without them, the page shows no diff. Refer to
  [Patch diff](observer-api.md#patch-diff).
- The phase, the cache publication, the cleanup and the attempt hosts come from
  the [request fields](observer-api.md#request-fields). Without them, the page
  shows the request state, the cache state and the attempt cleanup. It shows the
  phase as unknown and marks the other facts as not reported.
- The build result of an attempt needs the attempt field `build_state`.
- The coordinator progress of the last attempt and the load and memory of each
  host come from `progress` and `host`. Without them, the page shows these
  values as not available. Refer to
  [Coordinator progress](observer-api.md#coordinator-progress) and
  [Host load and memory](observer-api.md#host-load-and-memory).
- The table of jobs and transfers for each host needs the attempt field `hosts`.
  Without it, the page does not show the table. Refer to
  [Work by host](observer-api.md#work-by-host).
- [Public build results](public-results.md) need a controller and an observer
  that identify standalone commit builds.

To include the API and download origins in the **Get cache** command, configure
[`client_origin` and `cache_origins`](../README.md#get-a-builds-cache). To
require a login on every page, omit `public_results_dir`.

## Install with systemd

This method suits Debian 13 and other Linux hosts with systemd and
`/usr/bin/python3` version 3.11 or later. Run the steps as root.

1. Create the configuration directory and the credentials:

   ```sh
   install -d -m 0755 /etc/cuenca-dashboard
   install -m 0600 observer-token /etc/cuenca-dashboard/observer-token
   install -m 0600 viewer-password /etc/cuenca-dashboard/viewer-password
   ```

   For GitHub login, install only the observer token.

2. Copy [config.example.json](../config.example.json) to
   `/etc/cuenca-dashboard/config.json` with mode 0644. Set `observer_url`. Keep
   the credential paths under `/run/credentials/cuenca-dashboard.service/`.
   systemd copies the private files there when the service starts. For GitHub
   login, copy [config.github.example.json](../config.github.example.json)
   instead, and set `auth_url` and `public_origin` too.

3. Validate the archive and the configuration, and show the unit. This step
   changes nothing and does not read the credential files:

   ```sh
   python3 -I cuenca-dashboard-VERSION.pyz install-systemd \
     --archive cuenca-dashboard-VERSION.pyz --sha256 SHA256 --dry-run
   ```

4. Install and start the service:

   ```sh
   python3 -I cuenca-dashboard-VERSION.pyz install-systemd \
     --archive cuenca-dashboard-VERSION.pyz --sha256 SHA256
   ```

The installer does these steps:

1. It verifies the archive against the SHA-256.
2. It validates the configuration and the private credential files of the
   login mode. GitHub login uses only the observer token.
3. It copies the archive to
   `/opt/cuenca-dashboard/releases/SHA256/cuenca-dashboard.pyz`. A release
   directory is immutable. The installer stops if a different file is there.
4. It runs `check-config` with the new release before activation.
5. It writes `/etc/systemd/system/cuenca-dashboard.service`, then enables and
   restarts the service.
6. It checks that `/healthz` returns 200 and `/` asks for a login.
   With public results enabled, it checks that `/` returns 200 and
   `/api/queue` still requires login.

The unit runs the service as a dynamic user without capabilities. The file
system is read-only for the service, and limits apply to memory (384 MiB),
tasks (32), CPU (one core) and open files (256). The service accepts at most
eight concurrent connections. It closes a connection whose request does not
arrive completely within 15 seconds.

### Update and rollback

To update, run step 4 with the new archive and its SHA-256. To roll back, run
step 4 with the previous archive. Earlier releases stay under
`/opt/cuenca-dashboard/releases/`. Remove old release directories by hand when
you no longer need them. An update restarts only the dashboard. Builds and the
observer continue.

### Remove

```sh
systemctl disable --now cuenca-dashboard.service
rm /etc/systemd/system/cuenca-dashboard.service
systemctl daemon-reload
rm -r /opt/cuenca-dashboard /etc/cuenca-dashboard
```

Then ask the cluster operator to remove the dashboard token from the observer.

## Run in a container

The [Dockerfile](../Dockerfile) builds an image from the official Python image,
pinned by digest. The image contains only the release archive. It runs as user
65532 and has a health check.

1. Build the image:

   ```sh
   docker build -t cuenca-dashboard:VERSION .
   ```

2. In a deployment directory, create `config.json` from
   [deploy/docker/config.example.json](../deploy/docker/config.example.json).
   Set `observer_url`. In a container, the listener uses `0.0.0.0:8098` with
   `allow_non_loopback`. The published port binds to loopback on the host.

3. Put the credentials in `secrets/`. The container user must own them, and
   only that user may read them:

   ```sh
   install -d -m 0700 secrets
   install -m 0400 -o 65532 -g 65532 observer-token secrets/observer-token
   install -m 0400 -o 65532 -g 65532 viewer-password secrets/viewer-password
   ```

4. Copy [compose.example.yaml](../deploy/docker/compose.example.yaml) to
   `compose.yaml`, set the image tag, and start the service:

   ```sh
   docker compose up -d
   docker compose ps
   ```

The example runs the container with a read-only root file system, no
capabilities, `no-new-privileges`, and memory, process and CPU limits. To update,
build or load the new image, change the tag, and run `docker compose up -d`.
To roll back, set the previous tag.

## HTTPS frontend

The dashboard serves plain HTTP. Browsers send the viewer password or the
session cookie with each request, so an HTTPS frontend must terminate TLS. Use
the dashboard host name of your installation.

With GitHub login, the frontend must meet these conditions:

- Its HTTPS origin is the `public_origin` of the dashboard.
- It forwards the `Origin`, `Cookie` and `Content-Type` request headers and the
  `Set-Cookie` and `Location` response headers.
- It writes no access log for `/auth/callback`, because that address holds the
  GitHub code and state.

Use one of these frontends:

- Caddy: refer to [Caddyfile.example](../deploy/proxy/Caddyfile.example).
- nginx: refer to [nginx.example.conf](../deploy/proxy/nginx.example.conf).
- Another reverse proxy or a tunnel service: forward HTTPS requests to the
  listener without a change to the path, the `Authorization` header, or the
  response headers. Do not cache responses.

Run the frontend on the same host and connect it to the loopback listener. If
the frontend is on a different host, connect through a private encrypted link.
Then listen on that private address and set `allow_non_loopback`.

A tunnel service, for example Cloudflare Tunnel, is an optional integration. Its
connector forwards to `http://127.0.0.1:8098` on the dashboard host. Keep the
tunnel credential in the connector's configuration, not in the dashboard.

The frontend can block `/healthz` from outside. Local health checks use the
listener directly.

### Cloudflare Tunnel example

Create a locally managed tunnel in your Cloudflare account. Store its credential
JSON in `/etc/cuenca-dashboard-tunnel/credentials.json`, owned by root with mode
0600. Create a proxied CNAME from your dashboard hostname to
`TUNNEL_UUID.cfargotunnel.com`.

Copy [cloudflared.example.json](../integrations/cloudflare/cloudflared.example.json) to
`/etc/cuenca-dashboard-tunnel/config.json`. Replace the tunnel UUID and hostname.
The configuration contains no secret. Keep it root-owned with mode 0644. The credential
path names the file that systemd provides to the connector.

For Debian x86-64, install the pinned connector:

```sh
install -d -m 0755 /opt/cuenca-dashboard-tunnel
curl -fsSLo /opt/cuenca-dashboard-tunnel/cloudflared \
  https://github.com/cloudflare/cloudflared/releases/download/2026.11.2/cloudflared-linux-amd64
echo "56f13335143ec0e22772963290683a84a04114a35ec64cbc794a4d39ff9bb8cf  /opt/cuenca-dashboard-tunnel/cloudflared" | sha256sum -c
chmod 0755 /opt/cuenca-dashboard-tunnel/cloudflared
```

Copy [the connector unit](../integrations/cloudflare/cuenca-dashboard-tunnel.service) to
`/etc/systemd/system/cuenca-dashboard-tunnel.service`, then start it:

```sh
systemctl daemon-reload
systemctl enable --now cuenca-dashboard-tunnel.service
curl -fsS http://127.0.0.1:20248/ready
```

Allow outbound TCP and UDP port 7844. No public inbound port is needed. The
connector and dashboard use separate services and separate credentials.

## Health and operation

- `GET /healthz` returns `{"status":"ok"}` without a login. It shows that the
  process serves requests. It does not contact the observer.
- `cuenca-dashboard healthcheck --config PATH` calls `/healthz` on the local
  listener and exits with status 0 when the dashboard is healthy.
- The service writes one line to standard error when it starts, and one line
  each time the observer changes between available and unavailable. With
  systemd, read the lines with `journalctl -u cuenca-dashboard.service`. With
  a container, use `docker compose logs`.

If the observer is unavailable, the API requests return 503 and the page keeps
its last view with an error message. After 15 seconds without a good answer, the
page marks the view as stale and stops its elapsed-time counters. The dashboard
continues to run. A failure or restart of the dashboard has no effect on builds.

To change a credential, replace the file and restart the service. For the
observer token, the cluster operator must change the observer at the same time.

## Upgrade compatibility

A dashboard release supports one observer API version, shown by
`cuenca-dashboard version` and in the release manifest. Install a dashboard
release whose `observer_api` matches the observer of the cluster.
