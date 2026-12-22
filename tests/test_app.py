"""Request handling, credential and configuration rules of the dashboard."""
import base64
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error

from cuenca_dashboard import app as dashboard


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        for name in ('token', 'password'):
            path = self.root / name
            path.write_text(name + 'x' * 40)
            path.chmod(0o600)
        self.cfg = dict(listen='127.0.0.1:8098', observer_url='http://127.0.0.1:8099',
                        observer_token_file=str(self.root / 'token'), password_file=str(self.root / 'password'))
        self.app = dashboard.Dashboard(self.cfg)
        self.authorization = 'Basic ' + base64.b64encode(('viewer:' + 'password' + 'x' * 40).encode()).decode()

    def request(self, path, auth=True, method='GET'):
        handler = dashboard.handler(self.app).__new__(dashboard.handler(self.app))
        handler.path = path
        handler.command = method
        handler.headers = {'Authorization': self.authorization} if auth else {}
        handler.wfile = io.BytesIO()
        headers = {}
        status = []
        handler.send_response = status.append
        handler.send_header = headers.__setitem__
        handler.end_headers = lambda: None
        handler.dispatch()
        return status[0], handler.wfile.getvalue(), headers

    def test_every_route_requires_auth_and_mutations_are_disabled(self):
        for path in ('/', '/cluster', '/builds/build-1', '/api/queue', '/api/cluster', '/api/log/build-1',
                     '/api/request/build-1', '/api/diff/build-1', '/invalid'):
            status, _, headers = self.request(path, auth=False)
            self.assertEqual(status, 401)
            self.assertIn('Basic realm="Cuenca status"', headers['WWW-Authenticate'])
        self.assertEqual(self.request('/api/queue', method='POST')[0], 405)
        self.assertEqual(self.request('/healthz', auth=False, method='POST')[0], 401)

    def test_health_needs_no_login_and_does_not_contact_the_observer(self):
        self.app.fetch = lambda path: self.fail('health check contacted the observer')
        status, body, headers = self.request('/healthz', auth=False)
        self.assertEqual((status, body), (200, b'{"status":"ok"}'))
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertEqual(self.request('/healthz?x=1', auth=False)[0], 401)

    def test_only_fixed_proxy_routes_are_allowed(self):
        paths = []
        self.app.fetch = lambda path: paths.append(path) or b'{"requests":[]}'
        self.assertEqual(self.request('/api/queue')[0], 200)
        self.assertEqual(self.request('/api/cluster')[0], 200)
        self.assertEqual(self.request('/api/log/build-1')[0], 200)
        self.assertEqual(self.request('/api/request/build-1')[0], 200)
        self.assertEqual(self.request('/api/diff/build-1')[0], 200)
        self.assertEqual(paths, ['/v1/queue', '/v1/cluster', '/v1/log/build-1', '/v1/request/build-1', '/v1/diff/build-1'])
        for path in ('/api/log/../secrets', '/api/log/%2e%2e', '/api/log/build-1?x=y', '/api/cluster?host=other',
                     '/v1/requests', '//example.org', '/api/log/', '/api/log/' + 'a' * 55,
                     '/api/request/', '/api/request/../queue', '/api/request/Build-1', '/api/request/build-1/',
                     '/api/request/build-1?x=y', '/api/requests/build-1', '/v1/request/build-1',
                     '/api/diff/', '/api/diff/../queue', '/api/diff/build-1?x=y', '/v1/diff/build-1'):
            self.assertEqual(self.request(path)[0], 404)
        self.assertEqual(len(paths), 5)

    def test_build_page_serves_the_same_page_for_valid_request_ids_only(self):
        self.app.fetch = lambda path: self.fail('the build page contacted the observer')
        _, page, page_headers = self.request('/')
        for path in ('/cluster', '/builds/build-1', '/builds/' + 'a' * 54):
            status, body, headers = self.request(path)
            self.assertEqual((status, body), (200, page))
            self.assertEqual(headers['Content-Type'], 'text/html; charset=utf-8')
            self.assertEqual(headers['Content-Security-Policy'], page_headers['Content-Security-Policy'])
        self.assertEqual(self.request('/builds/build-1', method='POST')[0], 405)
        self.assertEqual(self.request('/cluster', method='POST')[0], 405)
        for path in ('/cluster/', '/cluster?x=y', '/cluster/head-1', '/builds/', '/builds','/builds/../api/queue', '/builds/%2e%2e', '/builds/Build-1',
                     '/builds/build-1/', '/builds/build-1?x=y', '/builds/build-1#log', '/builds/' + 'a' * 55,
                     '/builds/<script>', '/build/build-1'):
            self.assertEqual(self.request(path)[0], 404)

    def test_work_by_host_reads_the_documented_fields(self):
        # The observer reports cumulative job time. The page omits it.
        doc = (Path(__file__).resolve().parents[1] / 'docs' / 'observer-api.md').read_text()
        section = doc.split('## Work by host', 1)[1].split('\n## ', 1)[0]
        documented = re.findall(r'^- `([a-z_]+)`:', section, re.MULTILINE)
        self.assertEqual(documented[0], 'name')
        documented.remove('run_ms')
        self.assertNotIn(b'run_ms', self.app.html)
        fields = re.search(rb"const HOST_FIELDS=\[([^\]]*)\]", self.app.html).group(1).decode()
        self.assertEqual(re.findall(r"'([a-z_]+)'", fields), documented[1:])
        self.assertIn(b'id="work"', self.app.html)
        self.assertIn(b'Array.isArray(a.hosts)', self.app.html)

    def test_page_route_pattern_matches_the_request_id_rule(self):
        # The script reads the request ID from the path with the server's rule.
        self.assertEqual(dashboard.NAME.pattern, r'[a-z0-9][a-z0-9-]{0,53}\Z')
        self.assertIn(rb'/^\/builds\/([a-z0-9][a-z0-9-]{0,53})$/', self.app.html)
        # The script and the server name the same fixed page paths.
        self.assertEqual(dashboard.PAGES, ('/', '/cluster'))
        self.assertIn(b"location.pathname==='/cluster'", self.app.html)
        self.assertIn(b'href="/cluster"', self.app.html)
        for name in ('/api/request/', '/api/log/', 'history.replaceState', 'textContent'):
            self.assertIn(name.encode(), self.app.html)
        self.assertNotIn(b'innerHTML', self.app.html)

    def test_page_inserts_no_markup_and_loads_nothing_external(self):
        for name in (b'innerHTML', b'outerHTML', b'insertAdjacentHTML', b'document.write', b'eval(',
                     b'<link', b'@import', b'url(', b'src=', b'http://', b'https://'):
            self.assertNotIn(name, self.app.html)
        # Class names come from fixed maps, never from observer values.
        for pattern in (rb"'state '\+", rb"className='[^']*'\+[a-z]+\.", rb'className=[a-z]+\.'):
            self.assertIsNone(re.search(pattern, self.app.html), pattern)

    def test_page_links_the_commit_and_shows_the_patch_diff_as_text(self):
        page = self.app.html.decode()
        # The commit link comes only from a GitHub repository URL and a full commit; it opens no referrer.
        pattern = re.search(r'const REPOSITORY=/(.*)/;', page).group(1)
        self.assertTrue(pattern.startswith(r'^https:\/\/github\.com\/'))
        self.assertIn("r.repository+'/commit/'+r.commit", page)
        self.assertIn("rel='noopener noreferrer'", page)
        # The diff is read once from the dashboard route and reaches the page only as text.
        self.assertIn("get('/api/diff/'+encodeURIComponent(buildId))", page)
        script = page.split('const CHANGE=', 1)[1].split('function renderLogInfo', 1)[0]
        self.assertIn("text('span',line+", script)
        for value in ('added', 'modified', 'deleted', 'binary', 'large', 'omitted', 'base_unavailable', 'unchanged',
                      'truncated', 'base_available', 'omitted_files'):
            self.assertIn(value, script)

    def test_page_separates_outcome_publication_and_cleanup(self):
        page = self.app.html.decode()
        for label in ('Outcome', 'Cache publication', 'Cleanup', 'Timeline', 'Hosts', 'Attempts',
                      'Workspace setup and build', 'Stale', 'Time since the dashboard received new output.', 'Last build result',
                      'Request outcome pending', 'Recorded slots', 'Current load and memory include all processes on the host.'):
            self.assertIn(label, page)
        self.assertIn('Slot counts do not measure CPU use.', page)
        # Attempt slots are recorded allocation; the page never calls them held or reserved now.
        for claim in ('Slots for this build', 'Reserved slots (this build)', 'capacity held for it'):
            self.assertNotIn(claim, page)
        # Deferred releases are history, and an inactive log is not reported as silence.
        self.assertIn('Current release status unknown.', page)
        self.assertNotIn('release is pending', page)
        self.assertIn('Log not current', page)
        self.assertIn('if(busy.cluster||gone)return', page)
        # No state name that the observer never produces, and no claim of compiler progress.
        for claim in ('infra_failed', 'Compiling', 'ETA', 'percent', 'remaining'):
            self.assertNotIn(claim, page.split('<script>')[1])

    def test_page_and_contract_name_the_same_additive_fields(self):
        doc = (Path(__file__).resolve().parents[1] / 'docs' / 'observer-api.md').read_text()
        page = self.app.html.decode()
        for field in ('arrival', 'phase', 'phase_since', 'waiting', 'outcome', 'failure', 'failure_reason',
                      'retryable', 'cancel_requested', 'preparation', 'number', 'reused', 'publication', 'problem', 'deadline',
                      'deferred_at', 'recovery_required', 'placed', 'seen', 'confirmed', 'build_state',
                      'head', 'head_slots', 'workers', 'late_workers', 'cleanup_state', 'cleanup_deferred_hosts'):
            self.assertIn('`' + field + '`', doc)
            self.assertIn(field, page)
        phases = re.search(r"OBSERVER_PHASES=new Set\(\[([^\]]*)\]\)", page).group(1)
        documented = re.findall(r'^\| `([a-z_]+)` \|', doc, re.M)
        self.assertEqual(re.findall(r"'([a-z_]+)'", phases), documented)
        for value in ('preparation', 'placement', 'cache_backpressure', 'publisher', 'not_applicable', 'preparing',
                      'pending', 'published', 'reconciled', 'unconfirmed', 'authorization', 'source', 'revoked'):
            self.assertIn('`' + value + '`', doc)
            self.assertIn(value + ':', page)
        # The contract and the page do not use these names.
        for retired in ('intake', 'submission', 'stage', 'submitted', 'cache_state', 'nanoseconds'):
            self.assertNotIn(retired, doc.lower())
            self.assertNotIn(retired, page.lower())

    def test_progress_and_host_fields_match_the_contract(self):
        doc = (Path(__file__).resolve().parents[1] / 'docs' / 'observer-api.md').read_text()
        page = self.app.html.decode()
        script = page.split('<script>')[1]
        for field in ('progress', 'observed_at', 'stale', 'capacity', 'assigned', 'jobs_done', 'cpus', 'load1',
                      'memory_total_bytes', 'memory_available_bytes'):
            self.assertIn('`' + field + '`', doc)
            self.assertIn(field, script)
        groups = re.search(r"PROGRESS_GROUPS=\[\['([a-z]+)',[^\]]*\],\['([a-z]+)',", script).groups()
        fields = re.findall(r"'([a-z_]+)'", re.search(r'PROGRESS_FIELDS=\[([^\]]*)\]', script).group(1))
        self.assertEqual(groups, ('head', 'workers'))
        self.assertEqual(fields, ['workers', 'capacity', 'assigned', 'jobs_done'])
        for section in ('## Coordinator progress', '## Host load and memory', '## Field owners'):
            self.assertIn(section, doc)
        # The page reads no cgroup or CPU utilization field.
        for name in ('cpu_usage', 'cpu_cores', 'memory_bytes', 'cgroup'):
            self.assertNotIn(name, script)

    def test_progress_is_labelled_as_assignments_and_jobs_not_compilers(self):
        page = self.app.html.decode()
        script = page.split('<script>')[1]
        for label in ('Worker activity', 'Assigned slots', 'Assignments', 'Executed jobs',
                      'Registered workers', 'Capacity (slots)', 'Load and memory (whole host)'):
            self.assertIn(label, page)
        self.assertIn('Workers hold slots during execution and file transfers.', script)
        self.assertIn('Assignments include compilation and archive creation.', script)
        self.assertIn('Cuenca counts each assignment when it releases the slot.', script)
        self.assertIn('Load is the one-minute average for the entire host.', page)
        for claim in ('running compilers now', 'compilers running', 'CPU usage', 'CPU utilization', 'busy CPUs',
                      'Compiler count', 'Active compilers'):
            self.assertNotIn(claim, page)
        # Recorded allocation stays apart from registered capacity and assignments.
        self.assertIn('Recorded slots', page)
        self.assertIn('Recorded slots show the allocation when each host joined.', page)

    def test_assignment_and_executed_job_labels(self):
        page = self.app.html.decode()
        self.assertIn('>Assignments</span>', page)
        self.assertNotIn('Run time', page)
        self.assertNotIn('>Run</th>', page)
        self.assertIn('>Executed jobs</th>', page)
        self.assertIn('executed jobs', page)
        self.assertNotIn('Counts exclude Lake cache replays.', page)
        self.assertNotIn('>Jobs<', page)

    @unittest.skipUnless(shutil.which('node'), 'needs node to run the page script')
    def test_progress_freshness_follows_the_build_feed_and_keeps_completed_jobs(self):
        # Run the page's own freshness and jobs rules, taken unchanged from the page.
        script = self.app.html.decode().split('<script>')[1]
        rules = re.findall(r'^(?:const stale=|const PROGRESS_STATE=|const progressState=|const jobsSeen=|'
                           r'const keepJobs=).*$', script, re.M)
        self.assertEqual(len(rules), 5)
        driver = '''
const out=[],f={at:Date.now(),observed:null,failed:false,staleAfter:15000};
const label=base=>PROGRESS_STATE[progressState(base,f)][0];
out.push(label('current'),label('final'),label('ended'));
f.failed=true;out.push(label('current'),label('unknown'),label('final'),label('ended'));
f.failed=false;f.at=Date.now()-16000;out.push(label('current'),label('final'));
f.at=Date.now();out.push(label('current'));
out.push(keepJobs('head',5),keepJobs('head',3),keepJobs('head',null),keepJobs('head',9),keepJobs('workers',null));
console.log(JSON.stringify(out));
'''
        result = subprocess.run([shutil.which('node'), '-'], input='\n'.join(rules) + driver, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            'Current', 'Final snapshot', 'Ended',
            # A failed build answer turns a current or unknown snapshot into last known values.
            'Last known values', 'Last known values', 'Final snapshot', 'Ended',
            # So does an answer older than the stale bound, without a new answer.
            'Last known values', 'Final snapshot',
            'Current',
            # Completed jobs never fall for one attempt, and a missing count stays unknown.
            5, 5, 5, 9, None])

    def test_only_configured_public_origins_reach_the_session(self):
        self.assertEqual(json.loads(self.request('/api/session')[1]), {'auth': 'password'})
        hints = dict(client_origin='https://api.example.org:8443',
                     cache_origins={'algebra': 'https://objects.example.org'})
        self.app = dashboard.Dashboard(dict(self.cfg, **hints))
        self.assertEqual(self.request('/api/session', auth=False)[0], 401)
        self.assertEqual(json.loads(self.request('/api/session')[1]), dict(auth='password', **hints))
        for origin in (None, 1, 'http://127.0.0.1', 'https://x:65536', 'https://user@host',
                       'https://x/?signature=token', 'https://x\n', 'https://x;echo', 'https://$(id)'):
            with self.assertRaises(ValueError):
                dashboard.validate_config(dict(self.cfg, client_origin=origin))
            with self.assertRaises(ValueError):
                dashboard.validate_config(dict(self.cfg, cache_origins={'algebra': origin}))
        for invalid in ([], {'../project': 'https://objects.example.org'}):
            with self.assertRaises(ValueError):
                dashboard.validate_config(dict(self.cfg, cache_origins=invalid))

    @unittest.skipUnless(shutil.which('node'), 'needs node to run the page script')
    def test_live_hosts_and_published_cache_follow_different_states(self):
        model = self.app.html.decode().split('// model:start')[1].split('// model:end')[0]
        driver = """
const assert = require('node:assert/strict');
const active = {attempts:[{name:'a'}],phase:'running'};
assert.ok(showLiveHosts(active));
for(const r of [{attempts:[]},{phase:'collecting'},{phase:'finalizing'},
                {attempts:[{outcome:'abandoned'}]},{outcome:'failed'},{outcome:'succeeded'}]){
  assert.ok(!showLiveHosts({...active,...r}));
}
const published = {publication:{state:'published'}};
assert.ok(!canCollect({...active,...published}));
assert.ok(canCollect({...published,outcome:'failed'}));
assert.ok(canCollect({...published,outcome:'succeeded'}));
assert.ok(!canCollect({...published,outcome:'succeeded',patch:true}));
for(const state of ['pending','none','preparing','not_applicable',null]){
  assert.ok(!canCollect({outcome:'succeeded',publication:{state}}));
}
const api='https://api.example.org', store='https://objects.example.org';
const info=cacheInfo('build-1',api,store);
assert.equal(info.map,api+'/v1/repo-builds/build-1/cache/map');
assert.equal(info.local,'build-build-1/cache/outputs.jsonl');
assert.equal(info.command,'cuenca-client --url '+api+' --cache-origin '+store+' collect build-1 --output build-build-1 --cache');
assert.equal(cacheInfo('x;echo',api,store),null);
const fallback=cacheInfo('a',undefined,'https://x;echo');
assert.deepEqual(fallback.missing,['CUENCA_URL','CUENCA_CACHE_ORIGIN']);
assert.ok(!fallback.command.includes('echo'));
assert.equal(fallback.map,'/v1/repo-builds/a/cache/map');
"""
        result = subprocess.run([shutil.which('node'), '-'], input=model + driver, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'needs node to run the page script')
    def test_work_distribution_uses_executed_jobs(self):
        model = self.app.html.decode().split('// model:start')[1].split('// model:end')[0]
        driver = """
const assert = require('node:assert/strict');
const host = (name,jobs,run_ms) => ({name,jobs,run_ms,transfer_ms:10000,
    bytes_from_head:10,bytes_from_peers:20,bytes_to_head:30});
// The final worker snapshot and the individual job reports can differ.
const a = {head:'h',jobs:999,head_slots:32,hosts:[host('h',2,500),host('w',5,300),host(null,1,200)]};
const jobs = hostDistribution(a);
assert.deepEqual([jobs.total,jobs.peak,jobs.head,jobs.workers,jobs.unknown],[8,5,2,5,1]);
assert.deepEqual(jobs.rows.map(r=>[r.name,r.share]),[['w',5/8],['h',2/8],[null,1/8]]);
delete a.hosts[0].run_ms;
assert.deepEqual(hostDistribution(a),jobs);
assert.equal(hostDistribution({...a,head:null}).unknown,8);
assert.equal(hostDistribution({hosts:[]}).total,0);
assert.equal(hostDistribution({hosts:[host('h',0,0)]}).rows[0].share,null);
for (const hosts of [null,[null],Array(67).fill(a.hosts[0]),[host('h',-1,1)],
                     [a.hosts[0],host('w',Number.MAX_SAFE_INTEGER,0)]]) {
  assert.equal(hostDistribution({hosts}),null);
}
const live = n => distributionOf([{group:'head',value:9},{group:'workers',value:n}]);
assert.equal(live(0).rows[0].share,1);
assert.equal(live(3).rows[0].share,0.75);
assert.equal(live(null).total,null);
assert.deepEqual(live(null).rows.map(r=>r.share),[null,null]);
"""
        result = subprocess.run([shutil.which('node'), '-'], input=model + driver, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which('node'), 'needs node to run the page script')
    def test_timing_model_uses_only_recorded_times(self):
        # Run the page's pure timing model, taken unchanged from the page, with the stale clock rule.
        script = self.app.html.decode().split('<script>')[1]
        model = script.split('// model:start')[1].split('// model:end')[0]
        self.assertNotIn('document', model)
        self.assertNotIn('feeds', model)
        clock = re.findall(r'^(?:const stale=|function observerNow\().*$', script, re.M)
        self.assertEqual(len(clock), 2)
        driver = '''
const T0=Date.UTC(2026,10,24,15,0,0),t=s=>s==null?null:new Date(T0+s*1000).toISOString(),now=s=>T0+s*1000;
const S=c=>c.spans.map(s=>[s.lane,s.kind==='merged'?s.parts.join('+'):s.kind,Math.round((s.to-s.from)/1000),s.open]);
const M=c=>c.marks.map(m=>m.lane+':'+m.kind+(m.kind==='end'?':'+m.outcome:''));
const sec=v=>v==null?null:Math.round(v/1000);
const prep={number:1,machine:'head',placed:t(2),ended:t(10),outcome:'succeeded',reason:null,reused:true};
const out={};let c;
c=courseOf({phase:'done',outcome:'succeeded',arrival:t(0),ended:t(330),preparation:prep,attempts:[{placed:t(40),started:t(45),seen:t(300),ended:t(330),outcome:'succeeded'}]},now(900));
out.success=[S(c),M(c),sec(c.total),c.active];
c=courseOf({phase:'running',outcome:null,arrival:t(0),ended:null,preparation:prep,attempts:[{placed:t(40),started:t(45),seen:null,ended:t(100),outcome:'abandoned'},{placed:t(130),started:t(131),seen:null,ended:null,outcome:null}]},now(200));
out.retry=[S(c),M(c),sec(c.total)];
c=courseOf({phase:'preparing',outcome:null,arrival:t(0),ended:null,preparation:{number:2,machine:'worker',placed:t(110),ended:null,outcome:null},attempts:[{placed:t(40),started:t(45),seen:null,ended:t(100),outcome:'abandoned'}]},now(150));
out.moved=[S(c),M(c),sec(c.total)];
out.waiting=S(courseOf({phase:'source_queued',outcome:null,arrival:t(0),ended:null,preparation:null,attempts:[]},now(50)));
const failed={number:1,placed:t(5),ended:t(20),outcome:'failed',reason:'source'};
out.again=S(courseOf({phase:'source_queued',outcome:null,arrival:t(0),ended:null,preparation:failed,attempts:[]},now(50)));
out.refused=S(courseOf({phase:'done',outcome:'failed',arrival:t(0),ended:t(21),preparation:failed,attempts:[]},now(50)));
c=courseOf({phase:'done',outcome:'failed',arrival:t(0),ended:null,preparation:prep,attempts:[{placed:t(40),started:t(45),seen:null,ended:null,outcome:'failed'}]},now(1000));
out.unknownEnd=[S(c),M(c),c.total,sec(c.stop-c.arrival)];
c=courseOf({phase:'done',outcome:'succeeded',arrival:t(0),ended:t(60),preparation:prep,attempts:[{placed:t(20),started:t(20),seen:t(15),ended:t(60),outcome:'succeeded'}]},now(900));
out.order=[S(c),c.notes.length];
c=courseOf({phase:'done',outcome:'succeeded',arrival:1764000000000000000,ended:t(5),preparation:null,attempts:[]},now(9));
out.number=[c.arrival,c.total,M(c)];
const running={phase:'running',outcome:null,arrival:t(0),preparation:prep,attempts:[{placed:t(90),started:t(100)}]};
out.skew=S(courseOf(running,now(90))).at(-1);
const f={at:Date.now()-20000,observed:now(120),failed:false,staleAfter:15000};
out.stale=[S(courseOf(running,observerNow(f))).at(-1),observerNow(f)===now(120)];
out.scale=[scaleOf(0,5),scaleOf(330000,5)];
const split=c=>{const v=splitOf(c);return [sec(v.queue),sec(v.run)];};
out.split=[split(courseOf({phase:'done',outcome:'succeeded',arrival:t(0),ended:t(330),preparation:prep,attempts:[{placed:t(40),started:t(45),seen:t(300),ended:t(330),outcome:'succeeded'}]},now(900))),
 split(courseOf({phase:'running',outcome:null,arrival:t(0),ended:null,preparation:prep,attempts:[{placed:t(40),started:t(45),seen:null,ended:t(100),outcome:'abandoned'},{placed:t(130),started:t(131),seen:null,ended:null,outcome:null}]},now(200))),
 split(courseOf({phase:'done',outcome:'succeeded',arrival:t(0),ended:t(60),preparation:null,attempts:[{placed:null,started:t(20),seen:t(50),ended:t(60),outcome:'succeeded'}]},now(90)))];
console.log(JSON.stringify(out));
'''
        result = subprocess.run([shutil.which('node'), '-'], input=model + '\n'.join(clock) + driver, text=True,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            # Every boundary known: each kind of time apart; an end equal to the request end is zero.
            'success': [[[0, 'wait', 2, False], [0, 'prepare', 8, False], [0, 'hold', 30, False], [1, 'start', 5, False],
                         [1, 'build', 255, False], [1, 'after', 30, False], [0, 'tail', 0, False]],
                        ['1:end:succeeded', '0:end:succeeded'], 330, False],
            # A retry gets its own lane. The ended attempt without a result time joins its build and
            # after-result time and stops at its end; only the active build runs to now.
            'retry': [[[0, 'wait', 2, False], [0, 'prepare', 8, False], [0, 'hold', 30, False], [1, 'start', 5, False],
                       [1, 'build+after', 55, False], [0, 'hold', 30, False], [2, 'start', 1, False],
                       [2, 'build', 69, True]], ['1:end:abandoned'], 200],
            # A second preparation after an attempt sits after it in time. The observer reports only the
            # last preparation, so the waits before it can include earlier preparations.
            'moved': [[[0, 'earlier', 40, False], [1, 'start', 5, False], [1, 'build+after', 55, False],
                       [0, 'earlier', 10, False], [0, 'prepare', 40, True]], ['1:end:abandoned'], 150],
            # Before any preparation, and after a preparation that gave no source, the request waits.
            'waiting': [[0, 'wait', 50, True]],
            'again': [[0, 'wait', 5, False], [0, 'prepare', 15, False], [0, 'wait', 30, True]],
            'refused': [[0, 'wait', 5, False], [0, 'prepare', 15, False], [0, 'tail', 1, False]],
            # An ended attempt without later times stops at its last known time and stays unknown.
            'unknownEnd': [[[0, 'wait', 2, False], [0, 'prepare', 8, False], [0, 'hold', 30, False],
                            [1, 'start', 5, False]], ['1:missing', '0:missing'], None, 45],
            # A time earlier than the one before it is treated as not recorded.
            'order': [[[0, 'wait', 2, False], [0, 'prepare', 8, False], [0, 'hold', 10, False], [1, 'start', 0, False],
                       [1, 'build+after', 40, False], [0, 'tail', 0, False]], 1],
            # An arrival is an RFC 3339 time. A number is not recorded, never a time of 1970.
            'number': [None, None, ['0:missing', '0:end:succeeded']],
            # An observer time before the last record gives zero, never a negative span.
            'skew': [1, 'build', 0, True],
            # A stale feed freezes the observer time, and the open span ends there.
            'stale': [[1, 'build', 20, True], True],
            'scale': [{'step': 10000, 'max': 10000}, {'step': 120000, 'max': 360000}],
            # The overview numbers: queue time and build time. A span that joins both is unknown.
            'split': [[40, 290], [70, 130], [None, None]],
        })

    def test_page_sets_geometry_only_through_custom_properties(self):
        page = self.app.html.decode()
        script = page.split('<script>')[1]
        # One style and one script block without attributes, so the hashed policy covers them.
        self.assertEqual((page.count('<style'), page.count('<script')), (1, 1))
        for name in ("setAttribute('style'", 'cssText', 'createElementNS', 'SVG', 'style=', '.innerText'):
            self.assertNotIn(name, script)
        properties = re.findall(r"style\.setProperty\('([^']*)'", script)
        self.assertTrue(properties)
        self.assertTrue(all(p.startswith('--') for p in properties), properties)
        self.assertEqual(script.count('.style.'), script.count('.style.setProperty('))

    def test_html_has_hashed_csp_and_no_upstream_credentials(self):
        status, body, headers = self.request('/')
        self.assertEqual(status, 200)
        self.assertIn("script-src 'self' 'sha256-", headers['Content-Security-Policy'])
        self.assertNotIn('unsafe-inline', headers['Content-Security-Policy'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertNotIn(('token' + 'x' * 40).encode(), body)
        self.assertIn(b'textContent', body)
        self.assertIn(b'<title>Cuenca', body)

    def test_upstream_errors_do_not_leak_details(self):
        def failed(path):
            raise urllib.error.HTTPError('private', 403, 'secret details', {}, io.BytesIO(b'private'))
        self.app.fetch = failed
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            status, body, _ = self.request('/api/queue')
        self.assertEqual(status, 503)
        self.assertNotIn(b'private', body)
        self.assertIn('observer is unavailable: HTTP 403', log.getvalue())
        self.assertNotIn('secret details', log.getvalue())

    def test_observer_failures_are_logged_once_per_change(self):
        def failed(path):
            raise OSError('connection refused')
        self.app.fetch = failed
        with patch('sys.stderr', new_callable=io.StringIO) as log:
            for _ in range(3):
                self.assertEqual(self.request('/api/queue')[0], 503)
            self.app.fetch = lambda path: b'{}'
            self.assertEqual(self.request('/api/queue')[0], 200)
            self.assertEqual(self.request('/api/queue')[0], 200)
        self.assertEqual(log.getvalue().splitlines(), ['cuenca-dashboard: observer is unavailable: OSError',
                                                       'cuenca-dashboard: observer is available'])

    def test_a_request_that_arrives_slowly_loses_its_connection(self):
        with patch.object(dashboard, 'REQUEST_SECONDS', .5):
            server = dashboard.Server(('127.0.0.1', 0), dashboard.handler(self.app))
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.shutdown)
            started = time.monotonic()
            with socket.create_connection(server.server_address, timeout=10) as connection:
                connection.settimeout(.05)
                # Each byte arrives long before the limit; the request as a whole does not.
                while time.monotonic() - started < 10:
                    try:
                        connection.sendall(b'G')
                        if connection.recv(1) == b'':
                            break
                    except TimeoutError:
                        continue
                    except ConnectionError:
                        break
            self.assertLess(time.monotonic() - started, 5)
            with socket.create_connection(server.server_address, timeout=5) as connection:
                connection.sendall(b'GET /healthz HTTP/1.0\r\n\r\n')
                self.assertIn(b'200', connection.recv(100))

    def test_missing_request_maps_to_not_found(self):
        def missing(path):
            raise urllib.error.HTTPError('private', 404, 'missing', {}, io.BytesIO(b''))
        self.app.fetch = missing
        status, body, _ = self.request('/api/log/build-1')
        self.assertEqual((status, body), (404, b'{"error":"request is no longer available"}'))

    def test_upstream_is_bounded_and_authenticated(self):
        class Opener:
            def open(inner, request, timeout):
                self.assertEqual(request.full_url, 'http://127.0.0.1:8099/v1/queue')
                self.assertEqual(request.get_header('Authorization'), 'Bearer token' + 'x' * 40)
                self.assertTrue(request.get_header('User-agent').startswith('cuenca-dashboard/'))
                self.assertEqual(timeout, 30)
                return io.BytesIO(b'x' * (dashboard.MAX_RESPONSE + 1))
        self.app.opener = Opener()
        with self.assertRaisesRegex(ValueError, 'bound'):
            self.app.fetch('/v1/queue')

    def test_observer_json_is_reserialized_and_must_be_an_object(self):
        class Opener:
            def __init__(self, payload):
                self.payload = payload

            def open(self, request, timeout):
                return io.BytesIO(self.payload)
        self.app.opener = Opener(b'{"requests": [], "x": "<script>"}  ')
        self.assertEqual(self.app.fetch('/v1/queue'), b'{"requests":[],"x":"<script>"}')
        for payload in (b'[]', b'"text"', b'not json'):
            self.app.opener = Opener(payload)
            with self.assertRaises(ValueError):
                self.app.fetch('/v1/queue')

    def test_credentials_and_origins_are_restricted(self):
        (self.root / 'password').chmod(0o644)
        with self.assertRaises(ValueError):
            dashboard.Dashboard(self.cfg)
        for origin in ('http://8.8.8.8', 'http://example.org', 'https://user:password@example.org',
                       'https://example.org/path', 'https://example.org/', 'ftp://10.0.0.1', 'http://0.0.0.0',
                       'https://example.org?x=1', 'https://example.org:99999'):
            with self.assertRaises(ValueError):
                dashboard.validate_config(dict(self.cfg, observer_url=origin))
        for origin in ('https://observer.example.org', 'https://observer.example.org:8443', 'http://10.20.0.2:8099'):
            dashboard.validate_config(dict(self.cfg, observer_url=origin))

    def test_configuration_fields_are_exact(self):
        with self.assertRaises(ValueError):
            dashboard.validate_config(dict(self.cfg, upstream='http://127.0.0.1:8099'))
        for key in self.cfg:
            with self.assertRaises(ValueError):
                dashboard.validate_config({k: v for k, v in self.cfg.items() if k != key})
        with self.assertRaises(ValueError):
            dashboard.validate_config(dict(self.cfg, observer_token_file='token'))
        with self.assertRaises(ValueError):
            dashboard.validate_config(dict(self.cfg, allow_non_loopback='yes'))
        with self.assertRaises(ValueError):
            dashboard.validate_config([])

    def test_listener_is_loopback_unless_explicitly_widened(self):
        for listen in ('127.0.0.1:8098', '127.0.0.2:1024', '127.0.0.1:65535'):
            dashboard.validate_config(dict(self.cfg, listen=listen))
        for listen in ('127.0.0.1:80', '127.0.0.1:65536', '127.0.0.1', 'localhost:8098', '[::1]:8098',
                       '0.0.0.0:8098', '10.0.0.2:8098', '127.0.0.1:x'):
            with self.assertRaises(ValueError):
                dashboard.validate_config(dict(self.cfg, listen=listen))
        for listen in ('0.0.0.0:8098', '10.0.0.2:8098', '172.17.0.2:8098'):
            dashboard.validate_config(dict(self.cfg, listen=listen, allow_non_loopback=True))
        with self.assertRaisesRegex(ValueError, 'public'):
            dashboard.validate_config(dict(self.cfg, listen='8.8.8.8:8098', allow_non_loopback=True))

    def test_configuration_file_is_bounded(self):
        path = self.root / 'config.json'
        path.write_bytes(b' ' * (dashboard.MAX_CONFIG + 1))
        with self.assertRaisesRegex(ValueError, 'bound'):
            dashboard.read_config(path)

    def test_redirects_never_forward_upstream_credentials(self):
        self.assertIsNone(dashboard.NoRedirect().redirect_request(None, None, None, None, None, None))

    def test_systemd_readonly_credentials_require_the_protected_directory(self):
        path = self.root / 'password'
        path.chmod(0o440)
        self.root.chmod(0o750)
        with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(self.root)}):
            self.assertEqual(dashboard.secret(path), 'password' + 'x' * 40)
            for mode in (0o640, 0o460, 0o444):
                path.chmod(mode)
                with self.assertRaises(ValueError):
                    dashboard.secret(path)
            path.chmod(0o440)
            for mode in (0o770, 0o755):
                self.root.chmod(mode)
                with self.assertRaises(ValueError):
                    dashboard.secret(path)
            self.root.chmod(0o750)
            redirected = self.root / 'redirected'
            redirected.symlink_to(path)
            with self.assertRaises(ValueError):
                dashboard.secret(redirected)
        with patch.dict(os.environ, {'CREDENTIALS_DIRECTORY': str(self.root / 'other')}):
            with self.assertRaises(ValueError):
                dashboard.secret(path)

    def test_short_or_binary_credentials_are_rejected(self):
        path = self.root / 'password'
        for value in ('short', 'x' * 40 + ' y', 'x' * 40 + 'é'):
            path.write_text(value)
            with self.assertRaisesRegex(ValueError, 'invalid credential'):
                dashboard.secret(path)


if __name__ == '__main__':
    unittest.main()
