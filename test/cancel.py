"""Run cancellation uses existing controls and waits for owned cleanup."""
import contextlib
import fcntl
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT / 'asys-runtime')]
from asys.cli import arguments
from asys.lifecycle import Interrupted, LaunchError
from asys.runs import Runs
from asys.workflow import Launcher
from asys_runtime.channel import Reader, Writer, direction_root
from asys_runtime.files import read_json, write_json
from asys_runtime.queue import Queue


class RunCancellation(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='asys-cancel-test-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def saved(self, name='abcdef1234', **fields):
        directory = self.root / 'runs' / name
        directory.mkdir(parents=True)
        write_json(directory / 'run.json', {
            'id': name, 'kind': 'workflow', 'status': 'running', 'components_removed': False,
            **fields,
        })
        return directory

    def owner(self, directory):
        lease = (directory / 'launcher.lock').open('a+b')
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.addCleanup(lambda: None if lease.closed else lease.close())
        return lease

    def invoke(self, name='abcdef', **options):
        argv = ['cancel', name, '--root', str(self.root), '--json']
        for key, value in options.items():
            argv += ['--' + key, str(value)]
        args = arguments(argv)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            args.handler(args)
        return json.loads(output.getvalue())

    def test_whole_workflow_control_preserves_other_runs_and_reader_cursor(self):
        directory = self.saved()
        other = self.saved('unrelated-run')
        original = (other / 'run.json').read_bytes()
        lease = self.owner(directory)
        inbound = Reader(direction_root(directory / 'runtime', 'workflow', 'in'))
        outbound = Writer(direction_root(directory / 'runtime', 'workflow', 'out'))
        seen = []
        def engine():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                events = inbound.read(0)
                if events:
                    seen.extend(events)
                    event = events[0]
                    outbound.send('accepted', {'request': event['sequence'], 'runId': directory.name, 'status': 'cancelled'})
                    outbound.send('run.result', {'runId': directory.name, 'status': 'cancelled'})
                    record = read_json(directory / 'run.json')
                    write_json(directory / 'run.json', {**record, 'status': 'cancelled', 'components_removed': True})
                    lease.close()
                    return
                time.sleep(0.01)
        child = threading.Thread(target=engine)
        child.start()
        self.addCleanup(child.join, 3)
        with patch.object(Runs, 'snapshot', side_effect=AssertionError('No transcript replay')):
            result = self.invoke()
        self.assertEqual(result, {'id': directory.name, 'status': 'cancelled', 'cancellation_requested': True})
        self.assertEqual([(event['type'], event['data']) for event in seen], [('cancel', {'id': directory.name})])
        self.assertEqual(Reader(outbound.directory).cursor, 0)
        self.assertEqual((other / 'run.json').read_bytes(), original)
        self.assertFalse((other / 'runtime').exists())

    def test_single_worker_run_uses_queue_cancellation(self):
        directory = self.saved(kind='agent', environment='fixture', job_id='job')
        queue = Queue(directory / 'runtime/environments/fixture')
        (directory / 'jobs/job').mkdir(parents=True)
        queue.submit('program', 'job', directory=directory / 'jobs/job', workspace=self.root)
        lease = self.owner(directory)
        def monitor():
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if queue.state('job')['status'] == 'cancelled':
                    record = read_json(directory / 'run.json')
                    write_json(directory / 'run.json', {**record, 'status': 'cancelled', 'components_removed': True})
                    lease.close()
                    return
                time.sleep(0.01)
        child = threading.Thread(target=monitor)
        child.start()
        self.addCleanup(child.join, 3)
        self.assertEqual(self.invoke()['status'], 'cancelled')
        self.assertTrue(queue.cancel_requested('job'))

    def test_ambiguity_and_missing_owner_do_not_publish_requests(self):
        first = self.saved('abcdef1')
        second = self.saved('abcdef2')
        with self.assertRaisesRegex(ValueError, 'Ambiguous run'):
            self.invoke()
        with self.assertRaisesRegex(LaunchError, 'no active launcher'):
            self.invoke(first.name)
        self.assertFalse((first / 'runtime').exists())
        self.assertFalse((second / 'runtime').exists())

    def test_stopped_run_is_idempotent_and_timeout_does_not_fake_completion(self):
        directory = self.saved(status='cancelled', components_removed=True)
        (directory / 'launcher.lock').touch()
        self.assertFalse(self.invoke()['cancellation_requested'])
        self.assertFalse((directory / 'runtime').exists())
        write_json(directory / 'run.json', {'id': directory.name, 'kind': 'workflow', 'status': 'running'})
        self.owner(directory)
        Reader(direction_root(directory / 'runtime', 'workflow', 'in'))
        with self.assertRaisesRegex(LaunchError, 'still stopping'):
            self.invoke(timeout=0.02)
        self.assertEqual(read_json(directory / 'run.json')['status'], 'running')

    def test_cancelled_workflow_can_restart_saved_checkpoint(self):
        directory = self.saved(status='cancelled', system='fixture', dcomp=['dcomp'],
                               components={'engine': 'engine', 'workers': 'workers'}, links={})
        (directory / 'workflow').mkdir()
        (directory / 'workflow/workflow.sqlite').write_bytes(b'checkpoint')
        (directory / 'environment').mkdir()
        (directory / 'environment/component.dcomp').write_text('docker saved\n')
        (directory / 'engine').mkdir()
        host = Launcher(SimpleNamespace(root=self.root, run='abcdef', command='resume', human=False))
        with patch.object(host, 'document', return_value={'components': []}), \
                patch.object(host, 'engine_image', return_value='fixed'), \
                patch.object(host, 'refresh_environment') as refresh, \
                patch.object(host, 'start_components') as start, \
                patch.object(host, 'say'):
            host.setup_resume()
        self.addCleanup(host.lease.close)
        refresh.assert_called_once()
        start.assert_called_once()
        self.assertEqual(host.id, directory.name)

    def test_channel_cancellation_keeps_cancelled_host_status(self):
        host = Launcher(SimpleNamespace(root=self.root, command='run'))
        host.directory = self.saved()
        with self.assertRaises(Interrupted):
            host.report_result({'data': {'runId': host.directory.name, 'status': 'cancelled'}})
        self.assertEqual(host.record['status'], 'cancelled')


if __name__ == '__main__':
    unittest.main()
