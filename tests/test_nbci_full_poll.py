import os, sys, threading, time, unittest
from unittest import mock

ROOT = os.path.join(os.path.dirname(__file__), '..')
sys.path.insert(0, os.path.join(ROOT, 'runner', 'controller'))
sys.path.insert(0, os.path.join(ROOT, 'runner', 'alert-relay'))
os.environ.setdefault('DRY_RUN', '1')
import nbci  # noqa: E402


def job(i, created):
    return {'id': i, 'repo': 'r', 'name': 'j', 'labels': ['runner-vm'], 'created': created}


class FullPoll(unittest.TestCase):
    def setUp(self):
        self.saved = dict(nbci.EVENTS); nbci.POLL['thread'] = None

    def tearDown(self):
        nbci.EVENTS.clear(); nbci.EVENTS.update(self.saved); nbci.POLL['thread'] = None

    def test_given_polled_jobs_with_integer_ids_then_the_table_is_replaced_without_error(self):
        nbci.EVENTS['jobs'] = {1: job(1, 0)}                   # old webhook job, not seen by the poll: dropped
        with mock.patch.object(nbci, 'queued_jobs', return_value={2: job(2, 0), 3: job(3, 0)}):
            nbci.full_poll(None, {})
        self.assertEqual(sorted(nbci.EVENTS['jobs']), [2, 3])

    def test_given_a_webhook_job_queued_during_the_poll_then_it_survives_the_merge(self):
        def slow(gh, recent):
            nbci.EVENTS['jobs'][9] = job(9, time.time())       # arrives while the poll runs
            return {2: job(2, 0)}
        nbci.EVENTS['jobs'] = {}
        with mock.patch.object(nbci, 'queued_jobs', side_effect=slow):
            nbci.full_poll(None, {})
        self.assertEqual(sorted(nbci.EVENTS['jobs']), [2, 9])

    def test_given_the_poll_fails_then_the_table_is_kept_and_the_next_pass_polls_again(self):
        nbci.EVENTS['jobs'] = {1: job(1, 0)}; nbci.EVENTS['need_full_poll'] = False
        with mock.patch.object(nbci, 'queued_jobs', side_effect=RuntimeError('502')):
            nbci.full_poll(None, {})
        self.assertEqual(list(nbci.EVENTS['jobs']), [1])
        self.assertTrue(nbci.EVENTS['need_full_poll'])

    def test_given_a_poll_already_running_then_no_second_one_starts(self):
        gate = threading.Event()
        with mock.patch.object(nbci, 'queued_jobs', side_effect=lambda g, r: (gate.wait(5), {})[1]):
            self.assertTrue(nbci.start_full_poll(None, {}))
            self.assertFalse(nbci.start_full_poll(None, {}))   # the 30 s loop does not stack polls
            gate.set(); nbci.POLL['thread'].join(5)
            self.assertTrue(nbci.start_full_poll(None, {}))    # finished: the next pass may start one
            nbci.POLL['thread'].join(5)

    def test_given_a_slow_poll_then_starting_it_returns_at_once(self):
        gate = threading.Event()
        with mock.patch.object(nbci, 'queued_jobs', side_effect=lambda g, r: (gate.wait(5), {})[1]):
            t = time.time(); nbci.start_full_poll(None, {})
            self.assertLess(time.time() - t, 1)                # the tick never blocks on GitHub listing
            gate.set(); nbci.POLL['thread'].join(5)


class FakeGh:
    """GitHub stand-in: run lists keyed by query string, jobs keyed by run id."""
    def __init__(self, unfiltered, queued=(), in_progress=(), jobs=None, pushed='2999-01-01T00:00:00Z'):
        self.lists = {'per_page=30': list(unfiltered), 'status=queued&per_page=30': list(queued),
                      'status=in_progress&per_page=30': list(in_progress)}
        self.jobs, self.pushed = jobs or {}, pushed

    def __call__(self, path, method='GET', body=None, cache=False, app=False):
        if path.startswith('orgs/'):
            return [{'name': 'neonbee-devops', 'full_name': 'O/neonbee-devops', 'archived': False, 'pushed_at': self.pushed}]
        if '/jobs?' in path:
            v = self.jobs.get(int(path.split('/runs/')[1].split('/')[0]), [])
            if isinstance(v, Exception):
                raise v
            return {'jobs': v}
        return {'workflow_runs': self.lists[path.split('?', 1)[1]]}


def run(i, status):
    return {'id': i, 'status': status}


def gjob(i, status='queued', labels=('self-hosted', 'nb-auto')):
    return {'id': i, 'name': 'unit', 'status': status, 'labels': list(labels), 'created_at': '2026-12-02T16:55:17Z'}


class ActiveRuns(unittest.TestCase):
    def test_given_the_status_filter_returns_nothing_for_a_queued_run_then_the_unfiltered_list_still_finds_it(self):
        gh = FakeGh(unfiltered=[run(1, 'queued'), run(2, 'completed')])        # GitHub 2026-12-02: filtered lists empty
        self.assertEqual([r['id'] for r in nbci.active_runs(gh, 'O/neonbee-devops')], [1])

    def test_given_an_older_active_run_beyond_the_newest_page_then_the_filtered_list_still_finds_it(self):
        gh = FakeGh(unfiltered=[], in_progress=[run(7, 'in_progress')])
        self.assertEqual([r['id'] for r in nbci.active_runs(gh, 'O/neonbee-devops')], [7])

    def test_given_the_same_run_in_several_lists_then_it_is_returned_once(self):
        gh = FakeGh(unfiltered=[run(1, 'queued')], queued=[run(1, 'queued')])
        self.assertEqual([r['id'] for r in nbci.active_runs(gh, 'O/neonbee-devops')], [1])

    def test_given_only_completed_runs_then_none_is_active(self):
        gh = FakeGh(unfiltered=[run(1, 'completed')], queued=[run(2, 'completed')])
        self.assertEqual(nbci.active_runs(gh, 'O/neonbee-devops'), [])


class QueuedJobs(unittest.TestCase):
    def test_given_queued_nb_auto_jobs_in_a_run_the_status_filter_misses_then_the_poll_reports_them(self):
        gh = FakeGh(unfiltered=[run(46928579694, 'queued')],
                    jobs={46928579694: [gjob(1, 'completed'), gjob(2), gjob(3)]})
        out = nbci.queued_jobs(gh, {})
        self.assertEqual(sorted(out), [2, 3])
        self.assertEqual(out[2]['labels'], ['self-hosted', 'nb-auto'])
        self.assertEqual(out[2]['repo'], 'neonbee-devops')

    def test_given_the_repo_is_outside_the_poll_window_and_not_recent_then_it_is_not_polled(self):
        gh = FakeGh(unfiltered=[run(1, 'queued')], jobs={1: [gjob(2)]}, pushed='2000-01-01T00:00:00Z')
        self.assertEqual(nbci.queued_jobs(gh, {}), {})

    def test_given_a_listed_run_was_deleted_when_its_jobs_answer_404_then_it_is_dropped_and_the_other_runs_still_count(self):
        gone = RuntimeError('GET https://api.github.com/repos/O/neonbee-devops/actions/runs/5/jobs -> 404 {"message":"Not Found"}')
        gh = FakeGh(unfiltered=[run(5, 'queued'), run(6, 'queued')], jobs={5: gone, 6: [gjob(9)]})
        self.assertEqual(sorted(nbci.queued_jobs(gh, {})), [9])

    def test_given_a_jobs_read_fails_with_another_error_then_the_poll_still_fails_and_is_retried(self):
        gh = FakeGh(unfiltered=[run(5, 'queued')], jobs={5: RuntimeError('GET .../jobs -> 502 bad gateway')})
        with self.assertRaises(RuntimeError):
            nbci.queued_jobs(gh, {})


if __name__ == '__main__':
    unittest.main()
