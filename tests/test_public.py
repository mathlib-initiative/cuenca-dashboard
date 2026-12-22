"""Public results contain only selected fields of approved builds, not redacted private records."""
import json
from pathlib import Path
import tempfile
import unittest

from cuenca_dashboard import public

REPO = 'https://github.com/example/Algebra'
SHA = 'a' * 40
ALLOWED = {('algebra', REPO, SHA)}
REQUEST = dict(project='algebra', repository=REPO, commit=SHA, standalone_commit=True, patch=False,
               phase='done', outcome='succeeded', state='succeeded', arrival='2026-01-01T10:00:00Z',
               ended='2026-01-01T10:01:40Z', publication={'state': 'published'},
               attempts=[dict(hosts=[dict(name='private-host', jobs=400), dict(name='private-head', jobs=717)],
                              jobs=3000, name='private-attempt', workers=['private-worker'])])


def render(*items):
    return public.render(dict(requests=list(items), updated_at='2026-01-01T10:02:00Z', error='private-error'), ALLOWED)


class PublicTests(unittest.TestCase):
    def test_public_values_only(self):
        html = render(dict(REQUEST, id='private-id', targets=['private-target'], log='private-log',
                           error='private-error', new_field='private-field', diff='private-source'))
        for expected in [REPO + '/commit/' + SHA, '1,117', '1m 40s', 'Succeeded', 'Published',
                         "connect-src 'none'", '15000']:
            self.assertIn(expected.encode(), html)
        for hidden in [b'private-', b'3,000', b'/api/', b'fetch(', b'/auth/']:
            self.assertNotIn(hidden, html)

    def test_require_all_three_keys_and_positive_classification(self):
        for change in [dict(project='other'), dict(commit='b' * 40), dict(repository=REPO + 'x'),
                       dict(standalone_commit=False), dict(standalone_commit=1), dict(standalone_commit=None),
                       dict(patch=True), dict(patch=0), dict(phase='private-phase'), dict(outcome='private-status')]:
            self.assertNotIn(SHA.encode(), render(dict(REQUEST, **change)), change)
        for key in ['standalone_commit', 'patch', 'commit', 'repository', 'project']:
            self.assertNotIn(SHA.encode(), render({k: v for k, v in REQUEST.items() if k != key}))

    def test_running_build_and_malformed_inputs(self):
        active = dict(REQUEST, phase='running', state='running', outcome=None, ended=None,
                      publication={'state': 'private-cache'})
        html = render(None, {}, dict(REQUEST, arrival='private-time'), active)
        self.assertEqual(html.count(SHA.encode()), 1)
        self.assertIn(b'Running', html)
        self.assertIn(b'2m 00s', html)
        self.assertNotIn(b'private-', html)
        self.assertNotIn(b'1,117', html)

    def test_approvals_have_no_wildcards(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'allow.json'
            rule = dict(project='algebra', repository=REPO, commits=[SHA])
            path.write_text(json.dumps([rule]))
            self.assertEqual(public.approvals(path), ALLOWED)
            for change in [dict(commits=['*']), dict(commits=[SHA[:12]]), dict(project='*'),
                           dict(repository=REPO+'/..'), dict(repository='https://example.org/x/y'),
                           dict(commits=SHA), dict(unknown=True)]:
                path.write_text(json.dumps([dict(rule, **change)]))
                with self.assertRaises(ValueError):
                    public.approvals(path)

    def test_anonymous_distribution_and_timing(self):
        attempt = dict(head='private-a', head_slots=4, placed='2026-01-01T10:00:05Z', seen='2026-01-01T10:01:35Z',
                       workers=[dict(name='private-b', slots=16), dict(name='private-c', slots=8)],
                       hosts=[dict(name='private-b', jobs=100, run_ms=90000, bytes_from_peers=1048576),
                              dict(name='private-c', jobs=300, run_ms=10000, bytes_from_head=1024),
                              dict(name='private-a', jobs=100, run_ms=25000)])
        html = render(dict(REQUEST, attempts=[attempt]))
        self.assertNotIn(b'private-', html)
        for value in (b'Head</th><td>4', b'Worker 1</th><td>8', b'Worker 2</th><td>16', b'60.0%',
                      b'1 MiB', b'1 KiB', b'1m 30s', b'5s', b'View build', b'Work distribution'):
            self.assertIn(value, html)
        self.assertIn(b'Share of jobs', html)
        self.assertNotIn(b'Run time', html)
        self.assertNotIn(b'data-by=', html)
        for host in attempt['hosts']:
            del host['run_ms']
        self.assertEqual(html, render(dict(REQUEST, attempts=[attempt])))
        # Changing every private identifier leaves both the output and the link unchanged.
        renamed = json.loads(json.dumps(attempt).replace('private-', 'renamed-'))
        self.assertEqual(html, render(dict(REQUEST, attempts=[renamed], id='different')))

    def test_live_detail_shows_slots_without_inventing_job_totals(self):
        attempt = dict(head='private-head', head_slots=4, workers=[dict(name='private-worker', slots=16)])
        html = render(dict(REQUEST, state='running', phase='running', outcome=None, ended=None, attempts=[attempt]))
        self.assertIn(b'Head</th><td>4</td>', html)
        self.assertIn(b'Worker 1</th><td>16</td>', html)
        self.assertNotIn(b'private-', html)
        self.assertNotIn(b'Data transfers', html)
        self.assertNotIn(b'<progress', html)

    def test_no_machine_text_from_untrusted_values(self):
        attempt = dict(head='private-host', head_slots='private-count',
                       hosts=[dict(name='private-host', jobs=10, run_ms='private-time', bytes_from_head='private'),
                              dict(name=None, jobs=0, bytes_from_peers='private')])
        html = render(dict(REQUEST, attempts=[attempt]))
        self.assertNotIn(b'private', html)
        self.assertIn(b'Unclassified', html)

    def test_project_visibility_requires_explicit_public_store(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'cache.json'
            stores = dict(open=dict(public=True), default={}, private=dict(public=False), wrong=dict(public=1),
                          malformed=dict(public='true'), records=dict(public=True))
            projects = {k: dict(store=k) for k in stores}
            projects['unknown'] = dict(store='missing')
            path.write_text(json.dumps(dict(projects=projects, stores=stores, build_records_store='records')))
            self.assertEqual(public.public_projects(path), {'open'})

    def test_project_mode_limits_fields_and_includes_preparation_failures(self):
        queue = dict(requests=[dict(REQUEST, phase='done', outcome='failed', state='failed', attempts=[]),
                               dict(REQUEST, commit='b' * 40, patch=True),
                               dict(REQUEST, commit='c' * 40, standalone_commit=False),
                               dict(REQUEST, commit='d' * 40, project='elsewhere'),
                               dict(REQUEST, repository='https://github.com/example/..'),
                               dict(REQUEST, repository='https://github.com/example/Algebra?x=private'),
                               dict(REQUEST, commit='<script>'), None], updated_at='2026-01-01T10:00:00Z')
        html = public.render(queue, public.project_commits(queue, {'algebra'}))
        self.assertEqual(html.count(b'View build'), 1)
        self.assertIn(b'Failed', html)
        self.assertIn(SHA.encode(), html)
        self.assertNotIn(b'private', html)
