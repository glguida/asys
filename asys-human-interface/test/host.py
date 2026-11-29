import io
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "python"), str(ROOT.parent / "python"), str(ROOT.parent / "asys-runtime"), str(ROOT.parent / "test-support")]
from release_fixture import use_fixture_release  # noqa: E402
from asys_human.channel import Channel, RPCError
from asys_human.launcher import Launcher, arguments
from asys.human_service import SharedHumanService
from asys_human.presentation import request_document
from asys_human.prompt import FormPrompt, Quit
from asys_runtime.channel import Reader, Writer, direction_root
from asys.lifecycle import LaunchError, CommandTimeout


class HostTests(unittest.TestCase):
    def test_main_signal_handlers_release_claim_and_clean_up_without_event_lock_deadlock(self):
        script = r'''
import json, linecache, os, signal, sys, tempfile
from pathlib import Path
from unittest.mock import Mock, patch
root = Path(sys.argv[1])
sys.path[:0] = [str(root / 'asys-human-interface/python'), str(root / 'python'), str(root / 'asys-runtime')]
from asys_human import launcher
from asys_human.channel import Channel
os.environ.pop('ASYS_HUMAN_ATTACHMENT', None)
if sys.argv[2] == 'managed':
    os.environ['ASYS_HUMAN_ATTACHMENT'] = 'workflow-owned-terminal'
with tempfile.TemporaryDirectory(prefix='human-interrupt-') as directory:
    argv = ['--private', '--plain', '--root', directory]
    host = launcher.Launcher(launcher.arguments(argv))
    host.directory = Path(directory)
    host.name = 'trial-human'
    host.owned = [host.name]
    host.channel = Channel(host.directory / 'runtime', 'alice')
    host.active = {'worker': 'writer', 'id': 'decision', 'token': 'held'}
    host.setup = lambda: None
    host.call = Mock(return_value={})
    host.command = Mock(return_value='')
    host.document = Mock(return_value={'components': [{'name': host.name}, {'name': 'unrelated'}]})
    def execute():
        if sys.argv[2] == 'managed':
            os.kill(os.getpid(), signal.SIGINT)
            assert not host.interrupted.is_set(), 'The owner must cancel native work first'
            host.call.assert_not_called()
            host.command.assert_not_called()
            assert host.owned == [host.name] and host.active['token'] == 'held'
            # Only the owning workflow's later stop may release and remove it.
            os.kill(os.getpid(), signal.SIGTERM)
        elif sys.argv[2] == 'locked':
            with host.interrupted._cond:
                os.kill(os.getpid(), signal.SIGINT)
        else:
            injected = False
            def trace(frame, event, arg):
                nonlocal injected
                if not injected and event == 'line' and frame.f_locals.get('self') is host.interrupted:
                    safe_update = frame.f_code.co_name == 'set_from_signal'
                    unsafe_update = (frame.f_code.co_name == 'set' and
                        linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip() == 'self._flag = True')
                    if safe_update or unsafe_update:
                        injected = True
                        os.kill(os.getpid(), signal.SIGINT)
                return trace
            sys.settrace(trace)
            try:
                os.kill(os.getpid(), signal.SIGINT)
            finally:
                sys.settrace(None)
            assert injected
        assert host.interrupted.is_set()
        host.check_interrupt()
        raise AssertionError('Human interruption was lost')
    host.execute = execute
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    with patch.object(launcher, 'Launcher', return_value=host):
        assert launcher.main(argv) == 130
    host.call.assert_called_once_with('ReleaseTask', {'id': 'decision', 'token': 'held'}, True)
    assert host.command.call_args.args[0][-3:] == ['rm-component', 'asys', 'trial-human']
    saved = json.loads((host.directory / 'session.json').read_text())
    assert saved['active'] is None and saved['component_removed'], saved
    assert all(signal.getsignal(sig) is handler for sig, handler in previous.items())
'''
        for scenario in ['nested', 'locked', 'managed']:
            with self.subTest(scenario=scenario):
                result = subprocess.run([sys.executable, '-c', script, str(ROOT.parent), scenario],
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_received_reply_survives_acknowledgment_crossing_deadline(self):
        for delayed_operation in ('advance', 'prune'):
            with self.subTest(delayed_operation=delayed_operation), tempfile.TemporaryDirectory() as directory:
                channel = Channel(directory, 'alice')
                requests = Reader(direction_root(directory, 'human', 'in'))
                responses = Writer(direction_root(directory, 'human', 'out'))
                now = [0.0]
                result = {'tasks': [{'id': 'review', 'status': 'pending'}]}
                acknowledge = getattr(channel.output, delayed_operation)

                def poll():
                    request, = requests.read()
                    self.assertEqual(request['data']['method'], 'ListTasks')
                    responses.send('result', {'request': request['sequence'], 'result': result})

                def delayed_acknowledgment(*args):
                    self.assertIsNotNone(channel.reply, 'The response arrived before acknowledgment began')
                    self.assertLess(now[0], 30)
                    acknowledge(*args)
                    now[0] = 31.0

                with patch('asys_human.channel.time.monotonic', side_effect=lambda: now[0]), \
                        patch('asys_human.channel.time.sleep'), \
                        patch.object(channel.output, delayed_operation, side_effect=delayed_acknowledgment):
                    self.assertEqual(channel.call('', 'ListTasks', {'status': 'pending'}, poll), result)
                self.assertEqual(channel.output.cursor, 1)
                self.assertEqual(channel.input.last(), 1, 'A received response must not cause another request')
                self.assertIsNone(channel.waiting)
                self.assertIsNone(channel.reply)

    def test_missing_reply_still_times_out(self):
        with tempfile.TemporaryDirectory() as directory:
            channel = Channel(directory, 'alice')
            now = [0.0]

            def poll():
                now[0] = 31.0

            with patch('asys_human.channel.time.monotonic', side_effect=lambda: now[0]), \
                    patch('asys_human.channel.time.sleep'), self.assertRaises(RPCError) as raised:
                channel.call('', 'ListTasks', {'status': 'pending'}, poll)
            self.assertEqual(raised.exception.code, 'DeadlineExceeded')
            self.assertIn('ListTasks', str(raised.exception))
            self.assertEqual(channel.input.last(), 1)
            self.assertIsNone(channel.waiting)
            self.assertIsNone(channel.reply)

    def test_context_is_presented_without_terminal_controls(self):
        output = io.StringIO()
        description = request_document("alpha.human", {"id": "review", "inputJson": json.dumps({"title": "Review", "prompt": "Question\x1b[2J?",
                    "context": {"report": "full context"}, "form": {"type": "integer"}})}, {})
        lines = iter(["2", "y"])
        FormPrompt(description, output).read(lambda: next(lines))
        self.assertEqual(description["form"], {"type": "integer"})
        self.assertIn("full context", output.getvalue())
        self.assertNotIn("\x1b", output.getvalue())

    def test_fifo_deduplicates_and_filters_candidates_without_claiming_queued_work(self):
        with tempfile.TemporaryDirectory() as directory:
            channel = Channel(directory, "alice")
            output = Writer(direction_root(directory, "human", "out"))
            def attention(worker, id="same", **changes):
                task = {"id": id, "status": "pending", "inputJson": '{"prompt":"Question?"}', **changes}
                output.send("attention", {"worker": worker, "task": task})
            attention("alpha")
            attention("beta")
            attention("alpha")
            attention("private", inputJson='{"prompt":"Private?","candidates":["bob"]}')
            channel.pump()
            self.assertEqual(list(channel.queue), [("alpha", "same"), ("beta", "same")])
            self.assertEqual(channel.input.last(), 0, "queued questions are not claimed")
            channel.current = channel.queue.popitem(last=False)[0]
            attention("alpha")
            attention("beta", status="claimed")
            channel.pump()
            self.assertFalse(channel.queue)

    def test_global_and_private_handlers_have_explicit_endpoint_roles(self):
        self.assertFalse(arguments([]).private)
        self.assertTrue(arguments(['--private', '--name', 'run-human']).private)

    def test_root_selects_the_system_and_human_state_is_derived_beneath_it(self):
        with patch.dict(os.environ, {'ASYS_STATE_ROOT': '/ambient/state'}):
            self.assertEqual(arguments([]).root, Path('/ambient/state'))
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                args = arguments(['--root', str(root)])
                self.assertEqual(SharedHumanService(args).directory.parent, root / 'human')
                launcher = Launcher(arguments(['--private', '--root', str(root)]))
                class Prepared(Exception):
                    pass
                with patch.object(launcher, 'view', side_effect=Prepared), self.assertRaises(Prepared):
                    launcher.setup()
                try:
                    self.assertEqual(launcher.directory.parent, root / 'human')
                    self.assertTrue((launcher.directory / 'session.json').is_file())
                finally:
                    launcher.lease.close()

    def test_cleanup_recovers_an_unacknowledged_claim_and_removes_only_its_component(self):
        args = arguments(["--claimant", "alice"])
        launcher = Launcher(args)
        with tempfile.TemporaryDirectory() as directory:
            launcher.directory = Path(directory)
            launcher.name = "human-interface-test"
            launcher.channel = Channel(Path(directory) / "runtime", "alice")
            launcher.owned = [launcher.name]
            launcher.active = {"worker": "alpha.human", "id": "review", "claimId": "original"}
            calls, commands = [], []
            def call(method, body, cleanup=False):
                calls.append((method, body, cleanup))
                return {"token": "recovered"} if method == "ClaimTask" else {}
            with patch.object(launcher, "call", side_effect=call), patch.object(launcher, "document", return_value={"components": [
                    {"name": "unrelated-worker"}, {"name": launcher.name}]}), patch.object(launcher, "command", side_effect=lambda command, **kwargs: commands.append(command) or ""):
                self.assertTrue(launcher.close())
            self.assertEqual(calls, [("ClaimTask", {"id": "review", "claimant": "alice", "claimId": "original"}, True),
                                     ("ReleaseTask", {"id": "review", "token": "recovered"}, True)])
            self.assertEqual(commands[-1][-3:], ["rm-component", "asys", "human-interface-test"])
            self.assertFalse(launcher.owned)


class StatusMonitoringTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='human-status-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.host = Launcher(arguments(['--private', '--name', 'run-human']))
        self.host.directory = self.directory
        self.host.name = 'run-human'
        self.host.owned = ['run-human']
        self.host.channel = Channel(self.directory / 'runtime', 'alice')
        self.host.active = {'worker': 'writer', 'id': 'current', 'token': 'held'}
        self.healthy = {'components': [{'name': 'run-human',
                                       'status': {'status': 'running', 'health': 'healthy'}}]}
        self.now = 0
        clock = patch('asys_human.launcher.time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_status_timeouts_keep_claim_and_receive_requests_then_recover(self):
        output = Writer(direction_root(self.directory / 'runtime', 'human', 'out'))
        active = self.host.active.copy()
        with patch.object(self.host, 'document', side_effect=[CommandTimeout('busy'), CommandTimeout('busy'), self.healthy]) as document, \
                patch.object(self.host, 'say') as say:
            for step in range(2):
                self.now = step * 2
                output.send('attention', {'worker': 'peer', 'task': {'id': str(step), 'status': 'pending',
                            'inputJson': '{"prompt":"Review?"}'}})
                self.host.tick()
                self.assertEqual(self.host.active, active)
                self.assertEqual(self.host.owned, ['run-human'])
                self.assertIn(('peer', str(step)), self.host.channel.queue)
            self.assertEqual(say.call_count, 1, 'Repeated timeouts should not flood the terminal')
            self.now = 3
            self.host.tick()
            self.assertEqual(document.call_count, 2, 'Discovery retains its normal retry interval')
            self.now = 4
            self.host.tick()
            self.assertEqual(self.host.topology, self.healthy)
            self.assertEqual(self.host.active, active)
            self.assertEqual(len(self.host.channel.queue), 2)
            self.assertEqual(say.call_count, 2)
            self.assertIn('recovered', say.call_args.args[0])
            for call in document.call_args_list:
                self.assertEqual(call.kwargs['timeout'], 5)

    def test_status_timeout_does_not_hide_confirmed_component_failure(self):
        for components in [[], [{'name': 'run-human', 'status': {'status': 'exited', 'exit_code': 1}}],
                           [{'name': 'run-human', 'status': {'status': 'running', 'health': 'unhealthy'}}]]:
            with self.subTest(components=components), patch.object(self.host, 'say'), \
                    patch.object(self.host, 'document', side_effect=[CommandTimeout('busy'), {'components': components}]):
                self.host.next_discovery = 0
                self.now = 0
                self.host.tick()
                self.now = 2
                with self.assertRaises(LaunchError):
                    self.host.tick()

    def test_non_timeout_status_errors_remain_fatal(self):
        with patch.object(self.host, 'document', side_effect=LaunchError('invalid status')):
            with self.assertRaisesRegex(LaunchError, 'invalid status'):
                self.host.tick()

    def test_slow_timeout_leaves_time_to_process_channel_events_before_retry(self):
        def timeout(*args, **kwargs):
            self.now += kwargs['timeout']
            raise CommandTimeout('busy')

        with patch.object(self.host, 'document', side_effect=timeout) as document, patch.object(self.host, 'say'):
            self.host.tick()
            self.assertEqual(self.now, 5)
            output = Writer(direction_root(self.directory / 'runtime', 'human', 'out'))
            output.send('attention', {'worker': 'peer', 'task': {'id': 'new', 'status': 'pending',
                        'inputJson': '{"prompt":"Review?"}'}})
            self.host.tick()
            self.assertIn(('peer', 'new'), self.host.channel.queue)
            self.assertEqual(document.call_count, 1)
            self.now = 7
            self.host.tick()
            self.assertEqual(document.call_count, 2)

    def test_startup_status_timeout_is_not_ignored(self):
        with patch.object(self.host, 'document', side_effect=CommandTimeout('startup timed out')):
            with self.assertRaises(CommandTimeout):
                self.host.view()


class PrivateRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='human-recovery-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        use_fixture_release(self, self.directory, 'sha256:fixture')
        self.runtime = self.directory / 'runtime'
        self.runtime.mkdir()
        self.args = arguments(['--private', '--name', 'run-human', '--claimant', 'alice'])
        self.host = Launcher(self.args)
        self.component = {'name': 'run-human', 'image_id': 'sha256:fixture',
                          'status': {'status': 'running', 'health': 'healthy'},
                          'binds': [{'source': str(self.runtime), 'target': '/var/lib/asys-human'}],
                          'outputs': [{'name': 'human', 'service': 'asys.human.v1.Human'}]}
        self.saved = {'version': 1, 'system': self.args.system, 'component': 'run-human',
                      'dcomp': self.host.dcomp, 'endpoint': 'run-human.human', 'global': None,
                      'component_removed': False, 'persistent': True, 'claimant': 'bob',
                      'active': {'worker': 'writer', 'id': 'review', 'claimId': 'original'}}
        self.session = self.directory / 'session.json'
        self.session.write_text(json.dumps(self.saved))
        self.document = {'components': [self.component]}
        self.calls = []

    def rpc(self, worker, method, body, poll, **kwargs):
        self.calls.append((worker, method, body))
        replies = Reader(direction_root(self.directory, 'control', 'out')).read()
        self.assertFalse(any(event['type'] == 'attached' for event in replies),
                         'Attachment readiness was announced before claim recovery/discovery completed')
        if method == 'ClaimTask': return {'token': 'recovered'}
        if method == 'ReleaseTask': return {}
        if method == 'ListTasks':
            return {'tasks': [{'id': 'review', 'status': 'pending',
                              'inputJson': '{"prompt":"Review now?"}',
                              'metadataJson': '{"component":"writer"}'}]}
        self.fail('Unexpected RPC: ' + method)

    def test_attachment_releases_stale_claim_rediscovers_requests_and_retains_service(self):
        # Unacknowledged detach belongs to the former handler and cannot close
        # this fresh attachment or discard its saved claim.
        event = Writer(direction_root(self.directory, 'control', 'in')).send('detach', {})
        with patch.object(self.host, 'document', return_value=self.document), \
                patch.object(self.host, 'command') as command, patch.object(Channel, 'call', side_effect=self.rpc), \
                patch.dict(os.environ, {'ASYS_HUMAN_ATTACHMENT': 'fixture-attachment'}):
            self.host.setup()
            ready = [event for event in Reader(direction_root(self.directory, 'control', 'out')).read()
                     if event['type'] == 'attached']
            self.assertEqual([event['data'] for event in ready], [
                {'component': 'run-human', 'pid': os.getpid(), 'attachment': 'fixture-attachment'}])
            self.assertEqual(list(self.host.channel.queue), [('writer', 'review')])
            self.assertEqual(self.host.control.cursor, event['sequence'])
            self.assertTrue(self.host.persistent)
            self.assertFalse(self.host.owned)
            self.assertTrue(self.host.args.private)
            self.assertTrue(self.host.close())
            command.assert_not_called()
        self.assertEqual(self.calls[:2], [
            ('writer', 'ClaimTask', {'id': 'review', 'claimant': 'bob', 'claimId': 'original'}),
            ('writer', 'ReleaseTask', {'id': 'review', 'token': 'recovered'})])
        saved = json.loads(self.session.read_text())
        self.assertFalse(saved['component_removed'])
        self.assertIsNone(saved['active'])
        self.assertIsNone(saved['global'])

    def test_attachment_rejects_identity_mismatch_before_touching_session(self):
        for key, value in [('system', 'another'), ('component', 'another'),
                           ('dcomp', ['dcomp', '--state-root', '/another']),
                           ('global', 'human_endpoint'), ('component_removed', True), ('persistent', False)]:
            with self.subTest(field=key):
                self.session.write_text(json.dumps({**self.saved, key: value}))
                original = self.session.read_bytes()
                host = Launcher(arguments(['--private', '--name', 'run-human']))
                with patch.object(host, 'document', return_value=self.document), \
                        patch.object(host, 'command') as command, self.assertRaisesRegex(LaunchError, 'does not match'):
                    host.setup()
                self.assertIsNone(host.directory)
                self.assertEqual(self.session.read_bytes(), original)
                command.assert_not_called()

    def test_attachment_refuses_a_second_terminal(self):
        with (self.directory / 'handler.lock').open('a+b') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            with patch.object(self.host, 'document', return_value=self.document), \
                    self.assertRaisesRegex(LaunchError, 'already attached'):
                self.host.setup()
        self.assertIsNone(self.host.directory)

    def test_failed_claim_recovery_never_announces_attachment_readiness(self):
        with patch.object(self.host, 'document', return_value=self.document), \
                patch.object(self.host, 'command') as command, \
                patch.object(Channel, 'call', side_effect=RPCError('Unavailable', 'fixture offline')):
            try:
                with self.assertRaises(RPCError): self.host.setup()
                replies = Reader(direction_root(self.directory, 'control', 'out')).read()
                self.assertFalse(any(event['type'] == 'attached' for event in replies))
            finally:
                self.host.close()
            command.assert_not_called()

    def test_new_named_private_service_still_uses_creation_path(self):
        host = Launcher(arguments(['--private', '--name', 'new-human', '--root', str(self.directory)]))
        try:
            with patch.object(host, 'view', return_value={'components': []}), \
                    patch.object(host, 'command', return_value='sha256:fixture'), \
                    patch.object(host, 'attach') as create:
                host.setup()
            create.assert_called_once_with()
            self.assertFalse(host.persistent)
            self.assertEqual(host.name, 'new-human')
            replies = Reader(direction_root(host.directory, 'control', 'out')).read()
            self.assertEqual([event['data']['component'] for event in replies if event['type'] == 'attached'],
                             ['new-human'])
        finally:
            if host.lease: host.lease.close()

    def test_shared_terminal_attachment_keeps_its_existing_endpoint_role(self):
        self.session.write_text(json.dumps({**self.saved, 'global': 'human_endpoint'}))
        host = Launcher(arguments(['--claimant', 'alice']))
        with patch('asys_human.launcher.ensure_human', return_value=self.component), \
                patch.object(host, 'document', return_value=self.document), \
                patch.object(host, 'command') as command, patch.object(Channel, 'call', side_effect=self.rpc):
            host.setup()
            self.assertEqual(list(host.channel.queue), [('writer', 'review')])
            self.assertTrue(host.close())
            command.assert_not_called()
        self.assertEqual(json.loads(self.session.read_text())['global'], 'human_endpoint')

    def private_owner(self):
        host = Launcher(arguments(['--private', '--claimant', 'alice']))
        host.directory = self.directory
        host.name = 'run-human'
        host.channel = Channel(self.runtime, 'alice')
        host.control = Reader(direction_root(self.directory, 'control', 'in'))
        host.control_output = Writer(direction_root(self.directory, 'control', 'out'))
        host.owned = [host.name]
        host.image = 'sha256:fixture'
        host.active = {'worker': 'writer', 'id': 'review', 'claimId': 'original', 'token': 'claimed'}
        return host

    def test_signal_before_tick_honors_durable_detach_without_removing_component(self):
        host = self.private_owner()
        event = Writer(direction_root(self.directory, 'control', 'in')).send('detach', {})
        host.interrupted.set()
        with patch.object(host, 'call', return_value={}) as call, patch.object(host, 'command') as command:
            self.assertTrue(host.close())
            command.assert_not_called()
        call.assert_called_once_with('ReleaseTask', {'id': 'review', 'token': 'claimed'}, True)
        saved = json.loads(self.session.read_text())
        self.assertTrue(saved['persistent'])
        self.assertFalse(saved['component_removed'])
        self.assertIsNone(saved['active'])
        replies = Reader(direction_root(self.directory, 'control', 'out')).read()
        self.assertEqual(replies[0]['type'], 'detached')
        self.assertEqual(replies[0]['data'], {'request': event['sequence'], 'component': 'run-human'})

    def test_tick_detaches_before_releasing_claim_and_shutdown_preserves_it(self):
        host = self.private_owner()
        Writer(direction_root(self.directory, 'control', 'in')).send('detach', {})
        with self.assertRaises(Quit): host.tick()
        self.assertTrue(host.persistent)
        self.assertFalse(host.owned)
        self.assertEqual(json.loads(self.session.read_text())['active'], host.active)
        with patch.object(host, 'call', side_effect=RPCError('Unavailable', 'fixture offline')), \
                patch.object(host, 'command') as command:
            self.assertFalse(host.close())
            command.assert_not_called()
        saved = json.loads(self.session.read_text())
        self.assertFalse(saved['component_removed'])
        self.assertEqual(saved['active']['claimId'], 'original')


if __name__ == "__main__":
    unittest.main()
