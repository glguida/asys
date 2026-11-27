"""Startup notifications use the real workflow launcher and its durable channel."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT / 'asys-runtime')]
from asys import workflow
from asys.lifecycle import LaunchError
from asys.run import arguments
from asys.workflow import Launcher
from asys_runtime.channel import Writer


class StartupNotifications(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='asys-notify-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.environment = self.root / 'environment'
        self.environment.mkdir()
        (self.environment / 'workers.json').write_text(json.dumps({
            'version': 1, 'name': 'test', 'types': {'program': {'command': ['true']}}}))
        self.file = self.root / 'workflow.bpmn'
        self.file.write_text('<definitions id="Example"/>')
        self.read_fd, self.write_fd = os.pipe()
        os.set_blocking(self.read_fd, False)
        os.set_inheritable(self.write_fd, True)
        self.addCleanup(self.close_pipe)
        self.launcher = None

    def close_pipe(self):
        if self.launcher is not None:
            self.launcher.close()
        else:
            os.close(self.write_fd)
        os.close(self.read_fd)

    def messages(self):
        try:
            data = os.read(self.read_fd, 65536)
        except BlockingIOError:
            return []
        return [json.loads(line) for line in data.splitlines()]

    def message(self, event):
        return {'version': 1, 'event': event, 'id': self.launcher.id}

    def prepare(self, *args, **kwargs):
        self.launcher.record.update(environment='test', links={})
        self.launcher.definition = 'fixture'

    def new(self, *, human=False):
        args = arguments([str(self.environment), str(self.file), '--root', str(self.root),
                          '--workspace', str(self.root), '--notify-fd', str(self.write_fd),
                          *(['--human'] if human else [])])
        self.launcher = Launcher(args)
        self.launcher.owned = []
        def start():
            if human:
                self.launcher.human = SimpleNamespace(process=SimpleNamespace(poll=lambda: None),
                                                      close=lambda **kwargs: True)
        with patch.object(self.launcher, 'prepare_environment', side_effect=self.prepare), \
                patch.object(self.launcher, 'engine_image', return_value='sha256:fixture'), \
                patch.object(self.launcher, 'start_components', side_effect=start):
            self.launcher.setup()
        return self.launcher

    def resumed(self, *, status='cancelled', active=None, terminal=False):
        directory = self.root / 'runs/saved123'
        for child in ['workflow', 'environment', 'engine']:
            (directory / child).mkdir(parents=True, exist_ok=True)
        (directory / 'workflow/workflow.sqlite').touch()
        (directory / 'environment/component.dcomp').write_text('docker sha256:fixture\n')
        record = {'id': 'saved123', 'status': status, 'workflow': str(self.file),
                  'environment': 'test', 'system': 'test', 'dcomp': ['dcomp'], 'links': {},
                  'components': {'engine': 'engine', 'workers': 'workers'}}
        (directory / 'run.json').write_text(json.dumps(record))
        self.launcher = Launcher(arguments(['--resume', 'saved', '--root', str(self.root),
                                             '--notify-fd', str(self.write_fd)]))
        components = [] if active is None else [
            {'name': name, 'status': {'status': 'running', 'health': 'healthy'}}
            for name in record['components'].values()]
        state = {'runId': 'saved123', 'status': 'completed' if terminal else 'waiting',
                 'active': bool(active)}
        if terminal:
            state['result'] = {'runId': 'saved123', 'status': 'completed', 'output': {}}
        original_send = Writer.send
        def send(writer, kind, data):
            event = original_send(writer, kind, data)
            if kind == 'status':
                self.assertEqual(self.messages(), [self.message('run')])
                original_send(Writer(directory / 'runtime/channels/workflow/out'), 'accepted',
                              {'request': event['sequence'], **state})
            elif kind == 'recover':
                self.assertEqual(self.messages(), [])
                original_send(Writer(directory / 'runtime/channels/workflow/out'), 'accepted',
                              {'request': event['sequence'], **state, 'active': True})
            return event
        with patch.object(self.launcher, 'document', return_value={'components': components}), \
                patch.object(self.launcher, 'engine_image', return_value='sha256:fixture'), \
                patch.object(self.launcher, 'refresh_environment', side_effect=self.prepare), \
                patch.object(self.launcher, 'start_components'), patch.object(Writer, 'send', send):
            self.launcher.setup()
        self.launcher.owned = []
        return self.launcher

    def accepted_execution(self):
        launcher = self.launcher
        writer = Writer(launcher.directory / 'runtime/channels/workflow/out')
        original_events = launcher.events
        polls = 0
        def events(after):
            nonlocal polls
            polls += 1
            reply = {'request': launcher.request['sequence'], 'runId': launcher.id,
                     'workflowId': 'fixture', 'status': 'running'}
            if polls == 1:
                # A durable request and unrelated acknowledgements are not readiness.
                self.assertEqual(self.messages(), [])
                writer.send('accepted', {**reply, 'request': reply['request'] + 10})
                writer.send('accepted', {**reply, 'runId': 'other'})
            elif polls == 2:
                self.assertEqual(self.messages(), [])
                self.assertNotIn('workflow_id', json.loads((launcher.directory / 'run.json').read_text()))
                writer.send('accepted', reply)
            else:
                self.assertEqual(self.messages(), [self.message('ready')])
                self.assertEqual(os.read(self.read_fd, 1), b'')
                self.assertEqual(json.loads((launcher.directory / 'run.json').read_text())['workflow_id'], 'fixture')
                writer.send('run.result', {'runId': launcher.id, 'status': 'completed', 'output': {}})
            return original_events(after)
        with patch.object(launcher, 'events', side_effect=events), \
                patch.object(launcher.interrupted, 'wait'), contextlib.redirect_stdout(io.StringIO()):
            launcher.execute()
        self.assertEqual(polls, 3)

    def test_new_run_is_saved_before_notification_and_waits_for_matching_acceptance(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            launcher = self.new()
            self.assertEqual(self.messages(), [self.message('run')])
            saved = json.loads((launcher.directory / 'run.json').read_text())
            self.assertEqual(saved['id'], launcher.id)
            self.assertEqual(saved['status'], 'starting')
            self.accepted_execution()
        self.assertEqual(output.getvalue(), '')
        self.assertIn(f'Run {launcher.id}', errors.getvalue())
        self.assertIn('Running ', errors.getvalue())

    def test_human_suppressed_progress_does_not_suppress_notifications(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            launcher = self.new(human=True)
            self.assertEqual(self.messages(), [self.message('run')])
            self.accepted_execution()
        self.assertNotIn('Running ', errors.getvalue())
        self.assertIn('Running ', (launcher.directory / 'run.log').read_text())

    def test_cancelled_run_resume_keeps_identity_and_waits_for_engine(self):
        self.resumed()
        self.assertEqual(self.messages(), [self.message('run')])
        self.assertEqual(self.launcher.id, 'saved123')
        self.accepted_execution()

    def test_live_reattachment_requires_active_engine_status(self):
        self.resumed(status='running', active=True)
        self.assertEqual(self.messages(), [self.message('ready')])
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_terminal_reattachment_never_announces_ready(self):
        self.resumed(status='running', active=False, terminal=True)
        self.assertEqual(self.messages(), [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.launcher.execute()
        self.launcher.close()
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_inactive_reattachment_waits_for_verified_recovery(self):
        self.resumed(status='running', active=False)
        self.assertEqual(self.messages(), [self.message('ready')])
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_completed_saved_run_is_refused_without_notifications(self):
        with self.assertRaisesRegex(LaunchError, 'Cannot resume a completed run'):
            self.resumed(status='completed')
        self.launcher.close()
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_rejected_request_and_terminal_acceptance_never_announce_ready(self):
        for event_type in ['rejected', 'accepted']:
            with self.subTest(event_type=event_type):
                if self.launcher is not None:
                    self.launcher.close()
                    os.close(self.read_fd)
                    self.read_fd, self.write_fd = os.pipe()
                    os.set_blocking(self.read_fd, False)
                launcher = self.new()
                self.assertEqual(self.messages(), [self.message('run')])
                original_send = Writer.send
                def send(writer, kind, data):
                    event = original_send(writer, kind, data)
                    if kind == 'start':
                        outbound = Writer(launcher.directory / 'runtime/channels/workflow/out')
                        original_send(outbound, event_type, {'request': event['sequence'],
                            'runId': launcher.id, 'workflowId': 'fixture', 'status': 'completed', 'message': 'refused'})
                        original_send(outbound, 'run.result', {'runId': launcher.id, 'status': 'completed', 'output': {}})
                    return event
                with patch.object(Writer, 'send', send), contextlib.redirect_stdout(io.StringIO()):
                    if event_type == 'rejected':
                        with self.assertRaisesRegex(LaunchError, 'refused'):
                            launcher.execute()
                    else:
                        launcher.execute()
                launcher.close()
                self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_descriptor_is_not_inherited_and_cleanup_closes_it(self):
        self.new()
        self.assertFalse(os.get_inheritable(self.write_fd))
        child = subprocess.run([sys.executable, '-c',
            'import os,sys\ntry: os.fstat(int(sys.argv[1]))\nexcept OSError: sys.exit(0)\nsys.exit(1)',
            str(self.write_fd)], close_fds=False, check=False)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(self.messages(), [self.message('run')])
        self.launcher.close()
        self.launcher.close()
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_startup_failure_keeps_pipe_open_until_component_cleanup_finishes(self):
        launcher = self.new()
        self.assertEqual(self.messages(), [self.message('run')])
        def cleanup():
            self.assertEqual(launcher.record['status'], 'failed')
            with self.assertRaises(BlockingIOError):
                os.read(self.read_fd, 1)
            return True
        with patch.object(workflow, 'Launcher', return_value=launcher), patch.object(launcher, 'setup'), \
                patch.object(launcher, 'execute', side_effect=LaunchError('refused')), \
                patch.object(launcher, 'cleanup_components', side_effect=cleanup) as cleanup_call, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(workflow.run(launcher.args), 1)
        cleanup_call.assert_called_once()
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_cleanup_exception_still_closes_notification_descriptor(self):
        launcher = self.new()
        self.assertEqual(self.messages(), [self.message('run')])
        with patch.object(launcher, 'cleanup_components', side_effect=OSError('cleanup failed')), \
                self.assertRaisesRegex(OSError, 'cleanup failed'):
            launcher.close()
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_notification_write_failure_keeps_pipe_open_until_cleanup_finishes(self):
        launcher = self.new()
        self.assertEqual(self.messages(), [self.message('run')])
        def cleanup():
            with self.assertRaises(BlockingIOError):
                os.read(self.read_fd, 1)
            return True
        with patch.object(workflow, 'Launcher', return_value=launcher), patch.object(launcher, 'setup'), \
                patch.object(launcher, 'execute', side_effect=lambda: launcher.notify('ready')), \
                patch.object(workflow.os, 'write', side_effect=BlockingIOError('pipe full')), \
                patch.object(launcher, 'cleanup_components', side_effect=cleanup) as cleanup_call, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(workflow.run(launcher.args), 1)
        cleanup_call.assert_called_once()
        self.assertEqual(os.read(self.read_fd, 1), b'')

    def test_broken_startup_pipe_fails_through_existing_launcher_cleanup(self):
        # Keep the descriptor number occupied so cleanup cannot close a reused fd.
        os.close(self.read_fd)
        self.read_fd = os.open(os.devnull, os.O_RDONLY)
        args = arguments([str(self.environment), str(self.file), '--root', str(self.root),
                          '--workspace', str(self.root), '--notify-fd', str(self.write_fd)])
        launcher = self.launcher = Launcher(args)
        with patch.object(workflow, 'Launcher', return_value=launcher), \
                patch.object(launcher, 'cleanup_components', return_value=True) as cleanup, \
                patch.object(launcher, 'prepare_environment') as prepare, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(workflow.run(args), 1)
        self.assertIn('Could not send startup run notification', errors.getvalue())
        cleanup.assert_called_once()
        prepare.assert_not_called()
        self.assertEqual(json.loads((launcher.directory / 'run.json').read_text())['status'], 'failed')
        with self.assertRaises(OSError):
            os.fstat(self.write_fd)

    def test_broken_ready_pipe_also_fails_through_existing_cleanup(self):
        launcher = self.new()
        self.assertEqual(self.messages(), [self.message('run')])
        os.close(self.read_fd)
        self.read_fd = os.open(os.devnull, os.O_RDONLY)
        original_send = Writer.send
        def send(writer, kind, data):
            event = original_send(writer, kind, data)
            if kind == 'start':
                original_send(Writer(launcher.directory / 'runtime/channels/workflow/out'),
                              'accepted', {'request': event['sequence'], 'runId': launcher.id,
                                           'workflowId': 'fixture', 'status': 'running'})
            return event
        with patch.object(workflow, 'Launcher', return_value=launcher), patch.object(launcher, 'setup'), \
                patch.object(Writer, 'send', send), \
                patch.object(launcher, 'cleanup_components', return_value=True) as cleanup, \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(workflow.run(launcher.args), 1)
        self.assertIn('Could not send startup ready notification', errors.getvalue())
        cleanup.assert_called_once()
        self.assertEqual(json.loads((launcher.directory / 'run.json').read_text())['status'], 'failed')
        with self.assertRaises(OSError):
            os.fstat(self.write_fd)

    def test_cli_rejects_stdio_closed_read_only_nonpipe_and_unsupported_modes(self):
        with tempfile.TemporaryFile() as regular:
            for descriptor in ['-1', '0', '1', '2', 'invalid', '999999', str(self.read_fd), str(regular.fileno())]:
                with self.subTest(descriptor=descriptor), contextlib.redirect_stderr(io.StringIO()), \
                        self.assertRaises(SystemExit) as error:
                    arguments(['env', 'workflow.bpmn', '--notify-fd', descriptor])
                self.assertEqual(error.exception.code, 2)
        for command in [['env', 'worker', 'request'], ['--upgrade', 'saved']]:
            with self.subTest(command=command), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as error:
                arguments([*command, '--notify-fd', str(self.write_fd)])
            self.assertEqual(error.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
