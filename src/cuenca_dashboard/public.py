"""One-way export of public commit builds. The public server reads only index.html."""
from datetime import UTC, datetime
from html import escape
import hashlib
import json
import os
from pathlib import Path
import re
import time
from tempfile import NamedTemporaryFile
import urllib.request

from . import OBSERVER_API
from .app import MAX_CONFIG, MAX_RESPONSE, NAME, NoRedirect, observer_get, page, policy, secret, server_origin

REPO = re.compile(r'https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}')
COMMIT = re.compile('[a-f0-9]{40}')
PHASE = {'source_queued': 'Queued', 'queued': 'Queued', 'preparing': 'Preparing',
         'starting': 'Starting', 'running': 'Running', 'collecting': 'Collecting', 'finalizing': 'Finalizing'}
RESULT = {'succeeded': 'Succeeded', 'failed': 'Failed', 'cancelled': 'Cancelled'}
CACHE = {'pending': 'Pending', 'published': 'Published', 'preparing': 'Preparing',
         'none': 'Unpublished', 'not_applicable': '—'}


def approvals(path):
    with open(path, 'rb') as source:
        data = source.read(MAX_CONFIG + 1)
    if len(data) > MAX_CONFIG:
        raise ValueError('approval file too large')
    rules = json.loads(data)
    if not isinstance(rules, list):
        raise ValueError('expected an approval list')
    allowed = set()
    for rule in rules:
        if not isinstance(rule, dict) or set(rule) != {'project', 'repository', 'commits'}:
            raise ValueError('invalid approval fields')
        project, repo, commits = rule['project'], rule['repository'], rule['commits']
        if (not isinstance(project, str) or not NAME.fullmatch(project)
                or not isinstance(repo, str) or not REPO.fullmatch(repo) or repo.split('/')[-1] in ('.', '..')
                or not isinstance(commits, list)):
            raise ValueError('invalid approval')
        for sha in commits:
            if not isinstance(sha, str) or not COMMIT.fullmatch(sha):
                raise ValueError('expected a full commit')
            allowed.add((project, repo, sha))
    return allowed


def public_projects(path):
    """Use the installed Cuenca cache service's public-store flag. Never open store credentials."""
    with open(path, 'rb') as source:
        data = source.read(MAX_RESPONSE + 1)
    if len(data) > MAX_RESPONSE:
        raise ValueError('cache configuration too large')
    config = json.loads(data)
    projects, stores = config['projects'], config['stores']
    if not isinstance(projects, dict) or not isinstance(stores, dict):
        raise ValueError('invalid cache configuration')
    selected = set()
    for project, entry in projects.items():
        if not NAME.fullmatch(project) or not isinstance(entry, dict):
            continue
        key = entry.get('store')
        store = stores.get(key) if isinstance(key, str) else None
        if isinstance(store, dict) and store.get('public') is True and key != config.get('build_records_store'):
            selected.add(project)
    return selected


def project_commits(queue, projects):
    """The observer supplies the project repository from controller policy, never from a caller."""
    allowed = set()
    for item in queue['requests']:
        if not isinstance(item, dict):
            continue
        project, repo, sha = (item.get(key) for key in ('project', 'repository', 'commit'))
        if (isinstance(project, str) and project in projects and isinstance(repo, str)
                and REPO.fullmatch(repo) and repo.split('/')[-1] not in ('.', '..')
                and isinstance(sha, str) and COMMIT.fullmatch(sha)):
            allowed.add((project, repo, sha))
    return allowed


def timestamp(value):
    if not isinstance(value, str) or 'T' not in value:
        raise ValueError('missing timestamp')
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError('missing offset')
    return instant.astimezone(UTC)


def duration(start, end):
    seconds = int((end - start).total_seconds())
    if seconds < 0:
        return '—'
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}h {minutes:02}m'
    return f'{minutes}m {seconds:02}s' if minutes else f'{seconds}s'


def number(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def amount(n):
    return '—' if n is None else f'{n:,}'


def elapsed(ms):
    if ms is None:
        return '—'
    if ms == 0:
        return '0s'
    if ms < 1000:
        return f'{ms} ms'
    minutes, sec = divmod(ms // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours}h {minutes:02}m'
    return f'{minutes}m {sec:02}s' if minutes else f'{sec}s'


def size(n):
    if n is None:
        return '—'
    for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'):
        if n < 1024:
            return f'{n:,.1f} {unit}' if n % 1 else f'{n:,.0f} {unit}'
        n /= 1024
    return '—'


def machines(attempt):
    """Join privately by name. Only fixed roles, local ordinals and numeric counters leave this function."""
    head = attempt.get('head')
    workers = attempt.get('workers') or []
    hosts = attempt.get('hosts') or []
    if not isinstance(hosts, list) or len(hosts) > 66 or not isinstance(workers, list) or len(workers) > 64:
        return []
    slots = {}
    if isinstance(head, str) and head:
        slots[head] = number(attempt.get('head_slots'))
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        name = worker.get('name')
        if isinstance(name, str) and name and name != head:
            slots[name] = number(worker.get('slots'))
    fields = ('jobs', 'bytes_from_head', 'bytes_from_peers', 'bytes_to_head', 'transfer_ms')
    reports = {}
    unknown = []
    for host in hosts:
        name = host.get('name')
        counters = {key: number(host.get(key)) for key in fields}
        if isinstance(name, str) and name and name not in reports:
            reports[name] = counters
            slots.setdefault(name, None)
        else:
            unknown.append(counters)
    rows = []
    for name, count in slots.items():
        role = 'Head' if name == head else 'Worker' if head else 'Machine'
        rows.append(dict(role=role, slots=count, **reports.get(name, {})))
    rows.extend(dict(role='Unclassified', slots=None, **c) for c in unknown)
    # Worker numbers belong to this attempt only. Do not preserve inventory order.
    rows.sort(key=lambda r: (r['role'] != 'Head', -(r.get('jobs') or 0)))
    ordinals = {}
    for machine in rows:
        role = machine.pop('role')
        ordinals[role] = ordinals.get(role, 0) + 1
        machine['label'] = role if role == 'Head' else f'{role} {ordinals[role]}'
    return rows


def total(machines, field):
    reported = [m[field] for m in machines if field in m]
    return sum(reported) if reported and None not in reported else None


def timing(item, last, start, end):
    prep = item.get('preparation') or {}
    def time_of(obj, key):
        return timestamp(obj[key]) if obj.get(key) else None
    placed, seen = time_of(last, 'placed'), time_of(last, 'seen')
    prep_start, prep_end = time_of(prep, 'placed'), time_of(prep, 'ended')
    def interval(lo, hi):
        return duration(lo, hi) if lo and hi and lo <= hi else '—'
    queue = '—'
    if placed and prep_start and prep_end and start <= prep_start <= prep_end <= placed:
        queue = duration(start, placed - (prep_end - prep_start))
    elif placed and not prep and len(item.get('attempts', [])) == 1:
        queue = interval(start, placed)
    values = [('Queue', queue), ('Preparation', interval(prep_start, prep_end))]
    if len(item.get('attempts', [])) > 1:
        values = [('Attempts', len(item['attempts'])), ('Last preparation', interval(prep_start, prep_end))]
    values += [('Build' if len(item.get('attempts', [])) == 1 else 'Last build', interval(placed, seen or end)),
               ('Finalization', interval(seen, end))]
    return '<dl class="timing">' + ''.join(f'<div><dt>{k}</dt><dd>{v}</dd></div>' for k, v in values) + '</dl>'


def distribution(rows, finished):
    if not rows:
        return '<p>No machine report available.</p>'
    count = total(rows, 'jobs')

    def bar(machine):
        n = machine.get('jobs')
        share = n / count if n is not None and count else None
        if share is None:
            return '<span>—</span>'
        percent = '&lt;0.1%' if 0 < share < .001 else f'{share:.1%}'
        return (f'<progress aria-label="{machine["label"]} share" max="1" value="{share:.8f}"></progress>'
                f'<span>{percent}</span>')
    parts = ['<h2>Work distribution</h2><div class="scroll"><table class="work"><thead><tr>'
             '<th>Machine</th><th>Slots</th><th>Executed jobs</th><th class="share">Share of jobs</th>'
             '</tr></thead><tbody>']
    transfers = []
    for m in rows:
        parts.append(f'<tr><th>{m["label"]}</th><td>{amount(m["slots"])}</td>'
                     f'<td>{amount(m.get("jobs"))}</td>'
                     f'<td class="share"><div>{bar(m)}</div></td></tr>')
        if 'jobs' in m:
            transfers.append(f'<tr><th>{m["label"]}</th><td>{size(m["bytes_from_head"])}</td>'
                             f'<td>{size(m["bytes_from_peers"])}</td><td>{size(m["bytes_to_head"])}</td>'
                             f'<td>{elapsed(m["transfer_ms"])}</td></tr>')
    parts.append('</tbody></table></div>')
    if not finished:
        parts.append('<p>Cuenca reports work by machine when the attempt ends.</p>')
    if len(rows) > 1 and transfers:
        parts.append('<h2>Data transfers</h2><div class="scroll"><table><thead><tr><th>Machine</th>'
                     '<th>From head</th><th>From peers</th><th>To head</th><th>Transfer time</th>'
                     '</tr></thead><tbody>' + ''.join(transfers) + '</tbody></table></div>')
    return ''.join(parts)


def row(item, allowed, now):
    if item.get('standalone_commit') is not True or item.get('patch') is not False:
        return ''
    project, repo, sha = (item.get(key) for key in ('project', 'repository', 'commit'))
    if (project, repo, sha) not in allowed:
        return ''
    outcome = item.get('outcome')
    phase = item.get('phase')
    if phase == 'done' and outcome in RESULT and item.get('state') == outcome:
        label, tone = RESULT[outcome], outcome
        end = timestamp(item.get('ended'))
    elif phase in PHASE and outcome is None and item.get('state') not in RESULT:
        label, tone, end = PHASE[phase], 'active', now
    else:
        return ''
    start = timestamp(item.get('arrival'))
    attempts = item.get('attempts') or []
    last = attempts[-1] if attempts else {}
    if not outcome:
        last = dict(last, hosts=[])
    rows = machines(last)
    jobs = amount(total(rows, 'jobs')) if outcome else '—'
    count = len(rows) if rows else '—'
    publication = item.get('publication') or {}
    cache = CACHE.get(publication.get('state'), '—')
    # Link by public fields. Neither request IDs nor host names belong in the output.
    key = 'build-' + hashlib.sha256(f'{repo}/{project}/{sha}/{start.isoformat()}'.encode()).hexdigest()[:16]
    status = f'<strong class="{tone}">{label}</strong>'
    commit = f'<a href="{escape(repo)}/commit/{sha}" rel="noreferrer">{sha[:12]}</a>'
    wall = duration(start, end)
    link = f'<a class="open" href="#{key}">View build <span aria-hidden="true">→</span></a>'
    summary = (f'<tr><td><b>{escape(project)}</b></td><td>{commit}</td><td>{status}</td>'
               f'<td>{start:%d %b %H:%M:%S}</td><td>{wall}</td><td>{count}</td>'
               f'<td>{jobs}</td><td>{cache}</td><td>{link}</td></tr>')
    detail = (f'<article id="{key}" data-active="{int(outcome is None)}">'
              '<a class="back" href="#builds">← All builds</a>'
              f'<div class="heading"><h1>{escape(project)} <small>{sha[:12]}</small></h1>{status}</div>'
              f'<p>Submitted {start:%d %b %Y at %H:%M:%S UTC} · Cache {cache.lower()}</p>'
              f'<dl class="overview"><div><dt>Total time</dt><dd>{wall}</dd></div>'
              f'<div><dt>Executed jobs</dt><dd>{jobs}</dd></div>'
              f'<div><dt>Machines</dt><dd>{count}</dd></div></dl>'
              f'{distribution(rows, bool(outcome))}<h2>Timing</h2>{timing(item,last,start,end)}</article>')
    return summary, detail


def render(queue, allowed):
    rows, details, stamp = [], [], 'Unavailable'
    if queue is not None:
        now = timestamp(queue['updated_at'])
        stamp = now.strftime('%d %b %Y · %H:%M:%S UTC')
        if not isinstance(queue['requests'], list) or len(queue['requests']) > 100:
            raise ValueError('invalid queue')
        for item in queue['requests']:
            try:
                result = row(item, allowed, now)
            except (AttributeError, IndexError, KeyError, OverflowError, ValueError, TypeError):
                continue
            if result:
                rows.append(result[0])
                details.append(result[1])
    fallback = 'Build results unavailable' if queue is None else 'No public builds in the recent queue'
    body = ''.join(rows) or f'<tr><td colspan="9" class="empty">{fallback}</td></tr>'
    template = page('public.html').decode()
    csp = policy(template.encode()).replace("; frame-ancestors 'none'", '')
    csp = csp.replace("connect-src 'self'", "connect-src 'none'").replace(" 'self'", '')
    return template.replace('@POLICY@', csp).replace('@UPDATED@', stamp).replace('@ROWS@', body).replace('@DETAILS@', ''.join(details)).encode()


def landing(directory, login, signed_in=False):
    """Add the installed GitHub login to a fresh local export, without reading the observer."""
    template = page('public.html')
    try:
        with (Path(directory) / 'index.html').open('rb') as stream:
            age = time.time() - os.fstat(stream.fileno()).st_mtime
            html = stream.read(8 * 1024 * 1024 + 1)
        if not (0 <= age < 90 and len(html) <= 8 * 1024 * 1024 and html.startswith(b'<!doctype html>')
                and b'<!--login-button-->' in html and b'<!--login-script-->' in html):
            raise ValueError('missing or stale public page')
    except (OSError, ValueError):
        html = render(None, set())
    # Only the installed template and the shared login script determine the HTTP policy.
    script = b'<script>' + login.split(b'<script>', 1)[1].split(b'</script>', 1)[0] + b'</script>'
    button = b'<button id="start" type="button">Sign in with GitHub</button>'
    if signed_in:
        button = b'<a class="full" href="/">Full dashboard</a>'
        script = b''
    html = html.replace(b'<!--login-button-->', button).replace(b'<!--login-script-->', script)
    html = re.sub(rb'<meta http-equiv="Content-Security-Policy"[^>]*>', b'', html)
    csp = policy(template + script).replace("script-src 'self'", "script-src").replace("style-src 'self'", "style-src")
    return html, csp


def publish(args):
    directory = Path(args.directory)
    try:
        projects = public_projects(args.cache_config) if args.cache_config else None
        allowed = approvals(args.approvals) if projects is None else set()
        server_origin(args.observer_url, 'observer_url')
        token = secret(args.observer_token_file)
        opener = urllib.request.build_opener(NoRedirect())
        data = observer_get(args.observer_url, token, '/' + OBSERVER_API + '/queue', opener)
        queue = json.loads(data)
        if projects is not None:
            allowed = project_commits(queue, projects)
        html = render(queue, allowed)
        ok = True
    except Exception:
        # Replace previous results on failure. Never copy an upstream exception into a public file.
        html, ok = render(None, set()), False
    with NamedTemporaryFile(dir=directory, delete=False) as output:
        output.write(html)
    try:
        os.chmod(output.name, 0o644)
        os.replace(output.name, directory / 'index.html')
    finally:
        Path(output.name).unlink(missing_ok=True)
    if not ok:
        raise RuntimeError('public results unavailable. Check visibility settings, token and observer')
