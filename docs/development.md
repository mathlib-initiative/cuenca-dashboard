# Development and releases

## Layout

```text
src/cuenca_dashboard/   Application package
  app.py                HTTP handler, configuration and credential checks
  cli.py                Command-line entry points
  install.py            systemd installer
  dashboard.html        The page, with inline script and style
  login.html            The GitHub login page, with inline script and style
  public.py             Selects public builds and writes the public page
  public.html           Public results template
scripts/build-release   Builds the release archive and manifest
scripts/check           Runs the repository checks
scripts/preview         Serves the page locally with simulated builds
deploy/docker/          Container configuration and Compose examples
deploy/proxy/           HTTPS frontend examples
integrations/cloudflare/ Optional outbound tunnel example
tests/                  Unit, integration and release tests
```

The application uses only the Python standard library. Do not add a runtime
dependency without a concrete need.

## Checks

```sh
PYTHON=python3.13 scripts/check
```

The checks need Python 3.11 or later and Git. They run the unit tests and
validate the three example configurations. The integration tests start an observer
stub and the dashboard on loopback ports. The release tests create temporary Git
repositories, build the archive from their commits, and start it as a separate
process. The tests that run the page script need Node.js and are skipped without
it. The checks do not use the network beyond loopback.

The page content is fixed at release time. The service computes the content
security policy of each page from its inline script and style blocks when it
starts. A change to `dashboard.html` or `login.html` does not need a manual
hash update.

## Page design

The page is one HTML file with one `<style>` block and one `<script>` block.
The content security policy hashes both blocks, so keep them without
attributes. Do not use `style` attributes or load external assets.
Use local fonts. Keep the same inline lake mark on the dashboard, login and
public pages.

Use short labels and simple, active sentences. Omit text that repeats a
label. Use **Assignments** for released slots and **Executed jobs** for
per-host reports.

The charts are HTML elements. The script sets their position only
through CSS custom properties, such as `--a` (start) and `--w` (width), as
fractions of the axis.

The script keeps the timing and distribution calculations between the
`// model:start` and `// model:end` comments. The model reads observer fields
and a given observer time, and it uses no DOM. The tests run that block in
Node.js. [Timing charts](observer-api.md#timing-charts) defines each band.

Run `python3.13 scripts/preview` to check the layout at desktop and phone
widths. The script serves the same page and content security policy as the
installed dashboard. It reads no configuration and is excluded from releases.
Check a running request, a failed build with published artifacts, a build
that ran on the head alone and a build with several workers.

In the distribution chart, blue identifies the head and violet identifies
the other workers. Keep the group names and values visible without hover.
The [observer contract](observer-api.md#work-by-host) defines which
measurements are available during and after a build.

The timeline under **Build details** uses a separate scale for each request.
The band width and fill pattern distinguish phases. End marks differ in shape.

## Releases

1. Set `__version__` in `src/cuenca_dashboard/__init__.py`. Change
   `OBSERVER_API` only together with the observer.
2. Commit the change. Build the release from that commit:

   ```sh
   scripts/build-release --output dist --source-revision "$(git rev-parse HEAD)"
   ```

3. Publish the archive and the manifest in the dashboard release stream.
4. Build the image from a clean checkout of the same commit, and record its
   digest with the release.

The manifest field `source_revision` names the commit whose content is in the
archive. The script selects the source as follows:

- With `--source-revision COMMIT`, it reads the package from that exact commit
  through `git archive`. It does not read the working-tree package files. The
  value must be the full commit ID. The script compares each archived file with
  the blob of the commit and stops if Git export attributes changed or omitted
  a file.
- Without the option, in a clean Git checkout of this repository, it builds the
  tracked content of `HEAD` and records `HEAD`. Untracked files are not part
  of the archive.
- In all other cases, it builds the working-tree files, records `null`, and
  reports a development build. This applies to a changed checkout, a directory
  without Git, a checkout inside another repository, and the image build,
  because the build context contains no Git data.

The archive is reproducible: entries are sorted, stored without compression,
and carry fixed timestamps. The image build runs the same script. A clean
checkout of the release commit therefore gives the same archive bytes in the
image as in the release.

## Continuous integration

[.github/workflows/check.yml](../.github/workflows/check.yml) runs
`scripts/check` with Python 3.11, 3.12 and 3.13. You can also start the
workflow manually from GitHub Actions. A separate job builds the image,
starts it with generated test credentials, waits for the container health
check, and checks that `/` asks for a login. The workflow has read-only
repository access and uses no secrets.

## Base image

The [Dockerfile](../Dockerfile) pins the official `python:3.12-slim` image by
digest. To update it, select a new digest of a supported Python release, run
the checks, build the image, and run the container health check. Record the
change in the release notes.
