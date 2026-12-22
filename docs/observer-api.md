# Observer API v1 contract

The Cuenca observer runs in the cluster and belongs to the main Cuenca
repository. This document records the part of the observer API that the
dashboard uses. A change to these fields or rules needs a coordinated change in
both repositories, or a new API version.

## Data boundary

The observer answers only `GET` requests and writes nothing. It reads the
controller's request views, its stored attempt logs and source preparation
logs, and the status and the bounded attempt log of the configured hosts. Each
request view is a field-by-field projection of those records. Refer to
[Field owners](#field-owners).

The views do not contain error or reason text, principals, digests, environment
names, workspace handles, host paths, or worker addresses. Derived fields
take values from fixed sets. A recorded host name appears when it matches the
name rule, even after the host left the fleet. The log `text` is the build's own
output, and `targets` are the Lake targets of the request. The diff of a patch build has the project
paths and the text of the changed files: the build's own source.

The signed-in dashboard forwards the JSON objects and adds nothing. The page
shows every value as text. It maps enumerated values to labels and styles
through fixed tables.

The [public page exporter](public-results.md) reads only `/v1/queue`. It
requires a positive `standalone_commit` flag. The controller sets this flag
only for a build with no session and no patch. The observer also requires
an explicitly empty patch digest. A missing flag means the build is
ineligible for the public page. The exporter also checks the configured project
store or an explicit list of approved revisions.

## Requests

The dashboard sends only these requests to the configured `observer_url`:

| Request | Dashboard route |
| --- | --- |
| `GET /v1/queue` | `/api/queue` |
| `GET /v1/cluster` | `/api/cluster` |
| `GET /v1/log/REQUEST` | `/api/log/REQUEST` |
| `GET /v1/request/REQUEST` | `/api/request/REQUEST` |
| `GET /v1/diff/REQUEST` | `/api/diff/REQUEST` |

`REQUEST` matches `[a-z0-9][a-z0-9-]{0,53}`. The dashboard sends no query string.

Each request carries these headers:

- `Authorization: Bearer TOKEN`, with the dedicated dashboard token.
- `Accept: application/json`.
- `User-Agent: cuenca-dashboard/VERSION`.

## Responses

The observer answers with a JSON object. The dashboard reads at most 2 MiB and
waits at most 30 seconds. It does not follow redirects.

| Observer status | Dashboard status to the browser |
| --- | --- |
| 200 with a JSON object | 200 with the same object, re-serialized |
| 404 | 404 `{"error":"request is no longer available"}` |
| Any other status, a redirect, a timeout, or an invalid body | 503 `{"error":"build observer is unavailable"}` |

The dashboard does not pass observer headers, cookies, or error details to the
browser.

## Fields that the page uses

All fields are optional unless the text says otherwise. The page shows a
missing value as a dash, "Not reported" or "Unknown". It does not treat a
missing value as success or failure.

Every time is an RFC 3339 string from the controller clock, except the host
and progress times, which use the host clock. The observer sends `null` for a
time that is absent, zero, before the year 2000, or not a real calendar time
and offset. It keeps the fraction digits of a valid time. The page applies the
same rules, and it treats any other value, such as a number, as not recorded.

`/v1/queue`:

- `updated_at`: RFC 3339 time of the snapshot.
- `error`: an optional message for the operator.
- `requests` (required list), newest first in the controller's arrival
  order. Each item has `id`, `project`, `commit`, `repository`, `patch`,
  `standalone_commit` (boolean), `targets` (list of strings), `state`, `arrival`,
  `attempts`, and the [request fields](#request-fields).
  `arrival` is the time at which the controller took the request. Each attempt
  has `name`, `started`, `ended`, `outcome`, `jobs`, and `cleanup`.

Terminal request states are `succeeded`, `failed` and `cancelled`. The page
treats other states as active or queued.

`/v1/cluster`:

- `updated_at` and `error`, as for the queue.
- `machines` (required list). Each machine has `name`, `role`, `state`,
  `revision`, `attempts` (list of attempt names), `allocated_slots`,
  `max_slots`, `free_bytes`, `total_bytes`, and `error`. `allocated_slots` is
  the larger of the slots of the worker processes and the reserved slots on the
  host. It does not measure running compiler jobs. Each machine also has
  `observed_at` and `host`. Refer to [Host load and memory](#host-load-and-memory).

`/v1/log/REQUEST`:

- `request_id`, `attempt`, `phase`, `text` (a bounded log tail), `truncated`
  (boolean), `updated_at`, and `error`.

The log is the build log of the last attempt. It is the diagnostic of the last
source preparation when that preparation is the latest step: before the first
attempt, or after the controller prepared the source again. `attempt` is then
`null`. The controller keeps a preparation diagnostic only after the
preparation ends. The page shows at most the last 256 KiB of `text`.

`/v1/request/REQUEST`:

- `updated_at`, as for the queue.
- `request` (required object). It has the same fields as one item of the
  queue `requests` list, and an optional `error`. Its `id` must equal
  `REQUEST`.

This `request` also has `progress`. Refer to
[Coordinator progress](#coordinator-progress).

The observer reads only the records of that one request. The answer is
available while the observer keeps the request records, even after the request
leaves the 100 most recent requests of `/v1/queue`. The observer answers 404 for
an unknown request, for a request that it no longer keeps, and for a project
outside its allowlist.

## Request fields

Each request of `/v1/queue` and `/v1/request/REQUEST` has these fields. They
come only from the controller view. A value outside the listed set is
`other`, and the page shows it as an unknown value.

- `repository`: the project's GitHub repository from the project policy,
  `https://github.com/OWNER/REPO`, or `null` when the controller view has no
  valid one. The page links `commit` to `REPOSITORY/commit/COMMIT` only when
  both values have this form and the commit has 40 lowercase hex digits.
- `patch`: true for a patch build, else false. A patch build builds local
  changes on `commit`, its base commit. The page then calls the commit the
  base commit and reads the [patch diff](#patch-diff). A patch build publishes
  no cache, so its `publication` state is `not_applicable`.
- `phase`: one of the phases below.
- `phase_since`: the time at which the current phase began, or `null` when no
  record keeps it.
- `waiting`: why the request waits, or `null`. Values: `preparation` (the
  controller waits for capacity to prepare the source), `placement`,
  `cache_backpressure` (admission waits for unpublished cache work),
  `publisher` (the evidence waits for the cache publisher), `other`.
- `outcome`: `succeeded`, `failed` or `cancelled` after the request ended,
  else `null`. The outcome is the build result. It does not include the cache
  publication or the cleanup.
- `failure`: for a failed request, `build`, `outputs`, `infrastructure`,
  `preparation` (no usable source) or `authorization` (the policy no longer
  allows the build), else `null`.
- `failure_reason`: for a failed request, `lost`, `executor`, `interrupted`,
  `setup`, `killed`, `deadline`, `source` (the preparation refused the source
  of the commit), `revoked` (the policy changed), or `null`.
- `retryable`: for a failed request, a boolean, else `null`.
- `cancel_requested`: true when the controller records a cancel, else a
  boolean or `null`.
- `ended`: the time of the request end, or `null`.
- `preparation`: the last source preparation of the request, or `null` before
  the first one. The controller writes each preparation into its record before
  a machine prepares the source. It has:
  - `number`: 1 for the first preparation of the request. A higher number
    means that an earlier preparation gave no source, or that the controller
    lost or moved the source. The view has no times of earlier preparations.
  - `machine`: the preparing machine, or `null` as for the attempt `head`.
  - `placed`, `ended`: the controller's times, or `null`. `ended` is `null`
    while the preparation runs.
  - `outcome`: `succeeded`, `failed`, `cancelled`, `abandoned`, `other`, or
    `null` while the preparation runs.
  - `reason`: `source` or `infrastructure` for a failed preparation, else
    `null`.
  - `reused`: true when the machine reused a checked source of the same commit
    instead of a new capture.
- `publication`: the cache publication of the last attempt, or `null` before
  the first attempt. It has:
  - `state`: `not_applicable` (the attempt does not publish: the controller's
    attempt view has `publish` false, as for a project without native cache
    or a patch build),
    `preparing` (the controller prepares the evidence), `pending` (the
    evidence waits for the publisher), `published`, `none` (nothing to
    publish), `other`, or `null` while it is not known.
  - `problem`: true when the last preparation or publication try reported an
    error, or when the request is `finalizing` and its record has an error.
    The error text is not exposed.
  - `deadline`: the end of the publication wait, or `null`. After it, the
    request ends once its cleanup is confirmed, and the publication continues
    in the background.
  - `deferred_at`: the time at which the request ended before the publication,
    or `null`.
  - `recovery_required`: true when the head is kept for operator recovery.

A failed build can publish cache. The page therefore shows `outcome`,
`publication` and the cleanup as separate facts.

Phases, in order:

| Phase | Meaning | Start (`phase_since`) |
| --- | --- | --- |
| `source_queued` | The controller waits for capacity to prepare the source. | latest of arrival, preparation end and attempt end |
| `preparing` | Cuenca checks the source for this commit. | placement of the last preparation |
| `queued` | The controller waits to start an attempt or a retry. | latest of arrival, preparation end and attempt end |
| `starting` | The controller waits for the head to confirm the start. | placement |
| `running` | The head sets up the workspaces and runs Lake. | last start command |
| `collecting` | The controller copies the result files. | result received |
| `finalizing` | The controller prepares the cache evidence or waits for the publisher. | result received |
| `done` | The request ended. | end |
| `unknown` | The records do not identify the phase. | `null` |

If the controller discards a source, the request stays `queued` with
`waiting` set to `other` until the next preparation starts.

Attempt fields:

- `placed`, `seen`: times, or `null`. `started` and `ended` are `null` when
  they are absent or zero.
- `confirmed`: true when the head accepted the build.
- `build_state`: the state in the build result (`succeeded`, `failed`,
  `cancelled`), also before the attempt has an `outcome`, or `null`.
- `failure`, `failure_reason`: as for the request.
- `head`: the head host name, or `null` when the record has none or the name
  does not match the name rule. A host that left the fleet keeps its name.
- `head_slots`: the head capacity at placement, or `null`.
- `workers`: a list of at most 64 objects with `name` (or `null`, as for
  `head`) and `slots`, or `null` when the record is invalid. `slots` is the
  allocation that the attempt record keeps: made at placement, or when a late
  worker joined. It stays in the record after the hosts release it.
- `late_workers`: how many entries at the end of `workers` joined while the
  attempt ran.
- `hosts`: the job sums of each host of the attempt, or `null` while the
  attempt runs, when the build did not report them, or when the value is
  invalid. Refer to [Work by host](#work-by-host).
- `cleanup_state`: `done` (the build confirmed its cleanup; a workspace can
  be kept on purpose, such as a head kept for cache publication), `reconciled`
  (the controller confirmed it afterwards), `unconfirmed` (the result reports
  no cleanup), or `null` when no result or receipt exists.
- `cleanup_deferred_hosts`: the number of worker hosts whose release was
  deferred at the cleanup reconciliation, or `null`. The record does not show
  whether those hosts confirmed their release since.

Attempt slots and head capacity are recorded allocation. The cluster's
`allocated_slots` is the capacity held now. The request `progress` gives the
capacity that the coordinator workers registered and the slots assigned in
them. These are three different quantities, and the page shows them
separately. No field counts running compiler processes, measures CPU use, or
estimates the time to the end of a build.

During `finalizing`, the request `outcome` is still `null`, and the last
attempt's `build_state` carries the build result. The page shows that
result and keeps the request outcome pending.

## Patch diff

`/v1/diff/REQUEST` answers only for a patch build. Other requests, unknown
requests, requests outside the allowlist, and patch builds whose patch the
controller no longer keeps give 404. The answer has:

- `updated_at`, `request_id`, `base` (the base commit) and `repository`.
- `base_available`: true when the observer read the base commit from the
  public repository on GitHub. Without it, no file has a `change` or a
  `diff`, because the observer cannot tell an added file from a changed one.
- `complete`: false when a read of the base from the GitHub repository failed
  and can pass later. The page then reads the diff again.
- `files`: one object per added, replaced or deleted file, in path order.
- `omitted_files`: the number of files that the answer leaves out at its size
  limit.

Each file has:

- `path`: the path relative to the project root.
- `change`: `added`, `modified`, `deleted`, or `null` when the observer did
  not read the base of the file.
- `mode`: `0644` or `0755`, or `null` for a deleted file.
- `diff`: a unified diff against the base, with three lines of context, or
  `null`. The diff of an added file starts from `/dev/null`, and the diff of
  a deleted file ends in `/dev/null`. As in Git, lines end at line feeds, a
  last line without one is followed by `\ No newline at end of file`, and a
  carriage return at a line end shows as U+240D.
- `note`: `null`, or why the diff is absent or partial: `binary`, `large`,
  `omitted` (the size limit, the count of files read or the time limit of
  the rendering), `base_unavailable`, `unchanged` (the text equals the base;
  only the mode can differ), or `truncated` (the diff stops at a line end at
  its limit).

The observer reads the patch from the controller and the base files from
`https://raw.githubusercontent.com/OWNER/REPO/COMMIT/PATH`, without a
credential. It first reads `lean-toolchain` of the base commit, which every
base has: a private repository or an unreachable GitHub gives
`base_available` false. The limits are:

- The controller gives the text of a file of at most 256 KiB that is UTF-8
  without control characters other than tab, line feed, form feed and
  carriage return, and at most 1 MiB of text in all.
- The observer reads the base of at most 100 files, each at most 256 KiB,
  within 10 seconds. A file with more than 5,000 lines has no diff. The
  rendering of all diffs stops after 10 seconds; later files are omitted.
- One file's diff has at most 256 KiB, and the answer at most 1.5 MiB, of
  JSON text.

The observer keeps an answer for 60 seconds. The page reads the diff once, and
again after a failure or an incomplete answer, at most every 30 seconds. A
failed diff does not mark the observer unavailable. It shows each line of a diff
as text in a fixed style for added, removed and hunk lines. It opens the diffs
when the patch has at most 10 files.

## Work by host

At the end of each attempt, Cuenca records up to 66 entries in `hosts`.
Each entry gives the totals for one host, which can be the head.

- `name`: the host name, as for `head`. It is `null` for jobs of workers that
  named no host, or when the name does not match the name rule.
- `jobs`: the number of worker job reports for this host.
- `bytes_from_head`: the inputs that the head sent to the host.
- `bytes_from_peers`: the inputs that the host fetched from other workers.
- `bytes_to_head`: the outputs that the head fetched from the host.
- `transfer_ms`: the time of these three transfers, in milliseconds.
- `run_ms`: the sum of worker job run times on the host, in milliseconds.

Each count is a non-negative integer. If any value is invalid, the observer
returns `null` for the list. Concurrent jobs can have a total run time
longer than the attempt. Jobs on the head require no network transfer.

Each stub sends one job report to the coordinator. Reports include
compilation, code generation and archive creation. A failed command can
also produce a report. The coordinator adds the values for each participant.
The controller maps each participant to a host.

**Executed jobs** compares `hosts[].jobs` for the latest attempt.
The longest bar marks the host with the most jobs. Each share uses the
sum of all jobs, including jobs on hosts with an unknown role. A zero
total has no shares. The dashboard omits `run_ms`.

**Assignments** in the request list and the attempts table uses the
attempt's `jobs` field. Cuenca sums the released assignments in the final
worker status. A retry can use several assignments for one worker job.
A worker can also leave before Cuenca reads its final status.

Lake can count cache replays as jobs. Neither Cuenca count includes these
replays. The observer has no replay count. The difference between Lake's
total and either Cuenca count cannot tell you how many jobs Lake reused.

If only an earlier attempt reported host totals, the table in **Build details**
identifies that attempt. Its counts never enter the latest attempt's chart.

## Coordinator progress

The `request` of `/v1/request/REQUEST` has `progress`.
The queue does not carry it, so the queue never waits for the hosts. The value
is `null` or an object with these fields:

- `observed_at`: the time at which the build wrote the snapshot, by the
  clock of the head.
- `stale`: true when `observed_at` differs from the clock of the head by more
  than 10 seconds. The counts are then the last known values, not current
  ones.
- `head`: the head worker of the attempt, or `null`.
- `workers`: all other coordinator workers together, remote and local, late
  workers included, or `null`. There is no row per host.

`head` and `workers` have the same four counts. Each count is a non-negative
integer:

- `workers`: the number of registered coordinator workers.
- `capacity`: the slots that these workers registered with the coordinator.
- `assigned`: the slots held from assignment to release. This time includes
  the transfer of inputs and outputs. It is not a count of running compilers,
  and it does not measure CPU use.
- `jobs_done`: the number of assignments that the coordinator released.
  Each retry with a new assignment adds to the count. The live total
  retains the counts of workers that leave during the attempt.

The snapshot belongs to the last attempt, and the head of that attempt serves
it. The build writes it every 2 seconds while Lake runs, and once more at its
cleanup. The build does not wait for the disk. The head serves the snapshot
only until the attempt ends. The progress is `null` when no attempt exists,
after the attempt ended, when the head has no snapshot, or when the snapshot is
missing, too large or invalid. A progress problem does not change the answer
status or the build. The object has no addresses, worker
identities or paths. Lake reports no total, so no field gives a fraction of the
build or a time estimate.

Only the build page requests live progress. It compares `jobs_done` for the
head and the other workers as a group. If either count is unknown, the page
omits the total and both shares. The slot meters compare `assigned` with
`capacity` for each group.

- An observer without the field: "Not available".
- `null`, `null` groups and invalid counts: "Not reported" or "Unknown". The
  page never shows a missing count as zero.
- `stale: true`: "Last known values". A missing `stale`: "Freshness unknown".
- When the last request answer failed or is older than 15 seconds, a current
  or unknown snapshot also shows "Last known values". The page updates this
  label once a second, even without a new answer.
- The page drops the live coordinator table after the attempt ends. It uses
  the [host reports](#work-by-host) for the final breakdown.
- The page shows the final assignment count separately when it differs
  from the number of worker jobs.
- The page keeps the highest `jobs_done` that it saw for each group of the
  same attempt. A later lower or missing count does not replace it, and the
  page then says so. A new attempt starts from its own counts.
- The page shows the registered capacity and the assigned slots apart from the
  recorded attempt slots and from the host `allocated_slots`.

## Host load and memory

Each machine of `/v1/cluster` also has these fields:

- `observed_at`: the time of the host status that the observer read last, by
  the clock of the host, or `null`.
- `host`: values of the whole machine, or `null` when the host did not report
  them. It has `cpus` (the CPUs available to the host service), `load1` (the
  one-minute load average, a number), `memory_total_bytes` and
  `memory_available_bytes`. Each value can be `null`.

The values include every process on the host, even processes outside Cuenca.
The load average is not CPU use. The API reports no control group values and
no CPU use. The page reads no other host field.

The page shows "Not available" for an observer without `host`, "Not reported"
for `null`, and "unknown" for a `null` value. It marks the values as not
current when `observed_at` is more than 30 seconds before the `updated_at` of
the cluster answer, and it shows "Time unknown" when `observed_at` is `null`.
The host clock and the observer clock can differ by a few seconds.

## Field owners

Each owner projects its own records for a dedicated read-only observation
credential. The observer joins the views. The dashboard never receives these
credentials; it has only its own observer token. A change to an owner view that
changes a field of this document needs a change in the observer and in this
document.

- The controller owns the request: its identity (`id`, `project`, `commit`,
  `targets`), the project `repository`, the patch and its files, the arrival
  time and order, the state, times and cancel, `failure`, `failure_reason`,
  `retryable`, the source preparations, the cache publication, and the attempts
  with their hosts, recorded slots, `jobs` and cleanup. It replaces error text with booleans.
- The host service of each machine owns its `state`, `revision`, `attempts`,
  slots, disk, `observed_at` and `host`. The host service of the head serves
  `progress`, which the build on that head writes.
- The observer owns the derived fields (`phase`, `phase_since`, `waiting`,
  `outcome`), the project allowlist, the filter of host names, and the diff,
  which it renders from the patch and the base files on GitHub. It orders
  the queue by the controller's arrival order, never by a time text.

## Pages

The dashboard serves one page at `/`, `/cluster` and `/builds/REQUEST`. The
page reads its view from the path:

- At `/`, it polls `/api/queue` and `/api/cluster` every 5 seconds and the log
  of the selected request every 2 seconds. The selected build shows the job
  split when the queue includes a host report.
- At `/cluster`, it polls `/api/cluster` every 5 seconds and shows the host
  table.
- At `/builds/REQUEST`, it polls `/api/request/REQUEST` every 5 seconds and
  `/api/log/REQUEST` every 2 seconds. For a patch build, it reads
  `/api/diff/REQUEST` as the [patch diff](#patch-diff) section says.
  A 404 from the request or log route stops polling.

During the attempt, the build page also polls `/api/cluster` every 5 seconds.
It joins hosts by name. If the attempt has no `workers` field, the page shows
machines that list the attempt name in `attempts`. Once the controller collects
the result, the page stops reading the cluster and shows only recorded allocations.

Cache publication can finish after the request ends. When a terminal
request reports `published`, the page offers the request owner a collection
command. The [client API and download origins](../README.md#get-a-builds-cache)
come from dashboard configuration. The observer supplies no credentials
or public Lake revision URL.

The page marks a view as stale when its last good answer is older than 15
seconds (35 seconds for the log), and then stops its elapsed-time counters.
Elapsed times count from `updated_at`, so the browser clock does not change
them.

## Timing charts

The build page draws the request times as bands. It reads only the times
above and estimates no boundary. It draws one lane for the request and one lane
for each of the last 8 attempts. A table under the chart lists every span with
its times.

The overview shows two sums of these spans. The queue time is the sum of the
waiting, source preparation and head waiting kinds. The build time is the sum
of the start, build and after-result kinds of all attempts. The time until
the request end counts in neither sum. When a span joins steps of both sums,
the page shows both sums as unknown.

The kinds of time are:

| Kind | From, to | What it includes |
| --- | --- | --- |
| Waiting for source preparation | `arrival` or the end of an unsuccessful preparation to preparation `placed` | Wait for preparation capacity. |
| Before the last preparation | `arrival` or attempt `ended` to preparation `placed` when `number` exceeds 1 | Earlier waits and preparations. Cuenca records only the last preparation. |
| Source preparation | preparation `placed` to its `ended` | Cuenca checks the source or reuses a copy that it checked earlier. |
| Waiting for a head | preparation or previous attempt `ended` to attempt `placed` | Wait for the controller to select a head. |
| Start | `placed` to `started` | The controller sends the start command, including any retries. |
| Setup and build | `started` to `seen` | The head confirms the start, sets up the workspaces and runs Lake. The controller receives the result. |
| After the result | `seen` to attempt `ended` | The controller collects the result, handles cache publication and runs cleanup. |
| Request completion | last recorded event to request `ended` | Time until the controller records the final outcome. |

The page applies these rules:

- The request lane shows the waits and the last source preparation. Each
  attempt has its own lane. A retry never extends an earlier attempt.
- The last preparation sits in time order between the attempts that the
  controller placed before it and after it.
- A missing time joins its two known neighbours into one span that is marked
  "Not separated". A question mark shows a start or an end that is not
  recorded. An ended attempt without later times stops at its last known time
  and does not run to the present.
- Only the interval of the current phase of an active request runs to the
  observer time. All request times use the controller clock. A time that is
  earlier than the time before it is treated as not recorded.
- When a view is stale, the observer time stops at the last answer, and open
  bands stop there.
- No band shows the cache publication, because no record gives its time.
  The page shows no completion estimate.

The live distribution chart uses a continuous bar for each group. In
**Build details** and **Hosts**, the meters show one cell per slot up to 32
slots, and one bar above that. Each meter includes the counts. Assigned slot
meters turn grey when progress is no longer current.
