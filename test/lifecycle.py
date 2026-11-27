"""Host launchers must finish ownership changes and clean up only their own work."""
import fcntl
import json
import os
import signal
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "python"), str(ROOT / "asys-runtime")]
from asys.lifecycle import ComponentHost, CommandTimeout, Interrupted, LaunchError
from asys.execution import EnvironmentHost


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="asys-lifecycle-")
        self.addCleanup(directory.cleanup)
        self.host = ComponentHost(SimpleNamespace(system="test"))
        self.host.directory = Path(directory.name)
        self.host.say = lambda message: None

    def test_failed_command_keeps_diagnostics(self):
        with self.assertRaisesRegex(LaunchError, "Command failed \\(7\\)") as failure:
            self.host.command([sys.executable, "-c", "import sys; print('output'); print('diagnostic', file=sys.stderr); sys.exit(7)"])
        self.assertIn("diagnostic", str(failure.exception))
        self.assertIn("output", (self.host.directory / "commands.log").read_text())

    def test_nested_signals_and_signals_inside_event_wait_locks_finish_cleanup(self):
        # Subprocesses make a deadlock a bounded test failure. The trace injects
        # a second SIGINT exactly inside the first handler's token update; on
        # an ordinary Event this is inside the held condition lock.
        script = r'''
import json, linecache, os, signal, sys, tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
sys.path[:0] = [str(Path(sys.argv[1]) / 'python'), str(Path(sys.argv[1]) / 'asys-runtime')]
from asys import workflow, single_job
kind, scenario = sys.argv[2:]
with tempfile.TemporaryDirectory(prefix='asys-interrupt-') as root:
    args = SimpleNamespace(command='run', system='test', root=Path(root))
    host = workflow.Launcher(args) if kind == 'workflow' else single_job.SingleJob(args)
    host.id = 'test'
    host.directory = Path(root)
    host.record = {'id': 'test', 'status': 'running'}
    host.setup = lambda: None
    host.say = lambda message: None
    host.cleanup_components = Mock(return_value=True)
    def execute():
        if scenario == 'locked':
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
        assert host.interrupted.wait(0)
        host.check_interrupt()
        raise AssertionError('interruption was lost')
    host.execute = execute
    if kind == 'workflow':
        with patch.object(workflow, 'Launcher', return_value=host):
            code = workflow.run(args)
    else:
        code = single_job.run(host)
    assert code == 130, code
    host.cleanup_components.assert_called_once()
    saved = json.loads((Path(root) / 'run.json').read_text())
    assert saved['status'] == 'cancelled' and saved['components_removed'], saved
'''
        for kind in ['workflow', 'worker']:
            for scenario in ['nested', 'locked']:
                with self.subTest(kind=kind, scenario=scenario):
                    result = subprocess.run([sys.executable, '-c', script, str(ROOT), kind, scenario],
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_timeout_stops_helpers_even_after_their_parent_exits(self):
        heartbeat = self.host.directory / "heartbeat"
        helper = f"import time\nfrom pathlib import Path\np = Path({str(heartbeat)!r})\nwhile True:\n with p.open('a') as f: f.write('tick\\n')\n time.sleep(.02)"
        parent = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {helper!r}])"
        with self.assertRaisesRegex(LaunchError, "timed out"):
            self.host.command([sys.executable, "-c", parent], timeout=.5)
        saved = heartbeat.read_text()
        time.sleep(.1)
        self.assertEqual(heartbeat.read_text(), saved, "a helper must not outlive its cancelled command")

    def test_noncancellable_command_finishes_but_build_interrupts(self):
        marker = self.host.directory / "changed"
        command = [sys.executable, "-c", f"import time; time.sleep(.3); open({str(marker)!r}, 'w').close()"]
        timer = threading.Timer(.05, self.host.interrupted.set)
        timer.start()
        self.addCleanup(timer.join)
        with self.assertRaises(Interrupted):
            self.host.command(command)
        self.assertTrue(marker.exists(), "an explicitly noncancellable command finishes before shutdown")
        self.assertEqual(self.host.command([sys.executable, "-c", "print('cleanup')"], cleanup=True), "cleanup\n")
        self.host.interrupted.clear()
        timer = threading.Timer(.05, self.host.interrupted.set)
        timer.start()
        self.addCleanup(timer.join)
        build = self.host.directory / "build-finished"
        with self.assertRaises(Interrupted):
            self.host.command([sys.executable, "-c", f"import time; time.sleep(1); open({str(build)!r}, 'w').close()"], cancellable=True)
        self.assertFalse(build.exists())


    def test_slow_component_add_has_no_build_deadline(self):
        host = EnvironmentHost(SimpleNamespace(system='test'))
        host.directory = self.host.directory
        host.names = {'workers': 'worker'}
        host.say = lambda message: None
        clock = [0]
        child = Mock(pid=123, returncode=None)
        def communicate(timeout=None):
            if not clock[0]:
                clock[0] = 130
                raise subprocess.TimeoutExpired('add-component', timeout)
            child.returncode = 0
            return '', None
        child.communicate.side_effect = communicate
        with patch('asys.lifecycle.subprocess.Popen', return_value=child), \
                patch('asys.lifecycle.time.monotonic', side_effect=lambda: clock[0]), \
                patch('asys.lifecycle.os.killpg') as terminate:
            host.add('workers', 'environment', [])
            terminate.assert_not_called()
        self.assertEqual(host.owned, ['worker'])

    def test_component_add_interrupt_terminates_the_running_command(self):
        host = EnvironmentHost(SimpleNamespace(system='test'))
        host.directory = self.host.directory
        host.names = {'workers': 'worker'}
        host.say = lambda message: None
        child = Mock(pid=123, returncode=None)
        completed = []
        waiting = [True]
        def communicate(timeout=None):
            if waiting[0]:
                waiting[0] = False
                host.interrupted.set()
                raise subprocess.TimeoutExpired('add-component', timeout)
            if child.returncode != -15:
                completed.append('component applied')
                child.returncode = 0
            return '', None
        child.communicate.side_effect = communicate
        def terminate_group(pid, sig):
            self.assertEqual((pid, sig), (123, signal.SIGTERM))
            child.returncode = -15
        with patch('asys.lifecycle.subprocess.Popen', return_value=child), \
                patch('asys.lifecycle.os.killpg', side_effect=terminate_group) as terminate:
            with self.assertRaises(Interrupted):
                host.add('workers', 'environment', [])
        terminate.assert_called_once()
        self.assertEqual(completed, [])
        self.assertEqual(host.owned, ['worker'], 'retain ownership for cleanup inspection')

    def test_slow_removal_uses_remaining_cleanup_budget(self):
        for duration, success in [(45, True), (121, False)]:
            with self.subTest(duration=duration):
                self.host.owned = ['worker']
                document = {'components': [{'name': 'worker'}, {'name': 'unrelated'}]}
                clock, removed, children = [0], [], []
                def start(argv, **kwargs):
                    child = Mock(pid=123, returncode=None)
                    children.append(child)
                    waiting = [argv[-3:] == ['rm-component', 'test', 'worker']]
                    def communicate(timeout=None):
                        if child.returncode == -15:
                            return '', None
                        if waiting[0]:
                            waiting[0] = False
                            clock[0] += duration
                            raise subprocess.TimeoutExpired(argv, timeout)
                        if argv[-3:] == ['rm-component', 'test', 'worker']:
                            removed.append('worker')
                        child.returncode = 0
                        return '', None
                    child.communicate.side_effect = communicate
                    return child
                def terminate_group(*args):
                    children[-1].returncode = -15
                with patch.object(self.host, 'document', return_value=document), \
                        patch('asys.lifecycle.subprocess.Popen', side_effect=start), \
                        patch('asys.lifecycle.time.monotonic', side_effect=lambda: clock[0]), \
                        patch('asys.lifecycle.os.killpg', side_effect=terminate_group) as terminate:
                    self.assertEqual(self.host.cleanup_components(), success)
                    if success:
                        terminate.assert_not_called()
                        self.assertEqual(removed, ['worker'])
                        self.assertEqual(self.host.owned, [])
                    else:
                        terminate.assert_called_once()
                        self.assertEqual(removed, [])
                        self.assertEqual(self.host.owned, ['worker'])
                self.assertEqual(document['components'][-1], {'name': 'unrelated'})

    def test_component_add_interrupt_stops_actual_command_helpers(self):
        host = EnvironmentHost(SimpleNamespace(system='test'))
        host.directory = self.host.directory
        host.names = {'workers': 'worker'}
        host.say = lambda message: None
        ready = host.directory / 'ready'
        heartbeat = host.directory / 'add-helper-heartbeat'
        completed = host.directory / 'add-completed'
        helper = ("import time\nfrom pathlib import Path\n"
                  f"p = Path({str(heartbeat)!r})\n"
                  "for i in range(100):\n"
                  " with p.open('a') as f: f.write('tick\\n')\n"
                  " time.sleep(.02)\n")
        script = host.directory / 'add.py'
        script.write_text("import subprocess, sys, time\nfrom pathlib import Path\n"
                          f"subprocess.Popen([sys.executable, '-c', {helper!r}])\n"
                          f"Path({str(ready)!r}).touch()\n"
                          "time.sleep(1)\n"
                          f"Path({str(completed)!r}).touch()\n")
        host.dcomp = [sys.executable, str(script)]
        done = threading.Event()
        def interrupt_after_start():
            while not done.wait(.01):
                if ready.exists() and heartbeat.exists():
                    host.interrupted.set()
                    return
        thread = threading.Thread(target=interrupt_after_start)
        thread.start()
        try:
            with self.assertRaises(Interrupted):
                host.add('workers', 'environment', [])
        finally:
            done.set()
            thread.join()
        self.assertFalse(completed.exists())
        saved = heartbeat.read_text()
        time.sleep(.1)
        self.assertEqual(heartbeat.read_text(), saved)

    def test_cleanup_removes_only_owned_components_in_reverse_order(self):
        self.host.owned = ["workers", "workflow", "never-started"]
        evidence = self.host.directory / 'component-health.jsonl'
        evidence.write_text('{"component":"workers","health":"unhealthy"}\n')
        document = {"components": [{"name": name} for name in ["unrelated", "workers", "workflow"]]}
        commands = []
        def command(args, **options):
            self.assertTrue(options["cleanup"])
            commands.append(args)
            return "saved logs\n"
        with patch.object(self.host, "document", return_value=document), patch.object(self.host, "command", side_effect=command):
            self.assertTrue(self.host.cleanup_components())
        self.assertEqual(commands, [self.host.dcomp + ["logs", "test", "workers", "workflow"],
                                    self.host.dcomp + ["rm-component", "test", "workflow"],
                                    self.host.dcomp + ["rm-component", "test", "workers"]])
        self.assertEqual(self.host.owned, [])
        self.assertEqual((self.host.directory / "components.log").read_text(), "saved logs\n")
        self.assertEqual(evidence.read_text(), '{"component":"workers","health":"unhealthy"}\n')

    def test_failed_cleanup_keeps_remaining_ownership(self):
        self.host.owned = ["workers", "workflow"]
        document = {"components": [{"name": name} for name in self.host.owned]}
        def command(args, **options):
            if args[len(self.host.dcomp)] == "rm-component" and args[-1] == "workers":
                raise LaunchError("removal failed")
            return ""
        with patch.object(self.host, "document", return_value=document), patch.object(self.host, "command", side_effect=command):
            self.assertFalse(self.host.cleanup_components())
        self.assertEqual(self.host.owned, ["workers"])
        # Someone else's pending operation is never touched.
        foreign = {"components": [{"name": "unrelated"}], "operation": "apply"}
        with patch.object(self.host, "document", return_value=foreign), patch.object(self.host, "command") as execute:
            self.assertFalse(self.host.cleanup_components())
            execute.assert_not_called()
        self.assertEqual(self.host.owned, ["workers"])

    def test_cleanup_never_resumes_a_pending_system_operation(self):
        for present in [['unrelated'], ['workers', 'workflow', 'unrelated']]:
            with self.subTest(present=present):
                self.host.owned = ['workers', 'workflow']
                pending = {'components': [{'name': name} for name in present],
                           'operation': 'apply', 'phase': 'commit'}
                settled = {'components': pending['components']}
                with patch.object(self.host, 'document', side_effect=[pending, settled]), \
                        patch.object(self.host, 'command') as execute, \
                        patch.object(self.host, 'say') as say:
                    self.assertFalse(self.host.cleanup_components())
                    execute.assert_not_called()
                self.assertEqual(self.host.owned, ['workers', 'workflow'])
                self.assertIn('pending operation', say.call_args.args[0])

    def test_cleanup_reports_removal_failure_without_interpreting_error_prose(self):
        self.host.owned = ['worker']
        settled = {'components': [{'name': 'worker'}, {'name': 'unrelated'}]}
        commands = []
        def command(args, **kwargs):
            commands.append(args)
            if args == self.host.dcomp + ['rm-component', 'test', 'worker']:
                raise LaunchError('error: another dcomp operation is running for "test"')
            return ''
        with patch.object(self.host, 'document', return_value=settled), \
                patch.object(self.host, 'command', side_effect=command):
            self.assertFalse(self.host.cleanup_components())
        self.assertEqual(commands, [self.host.dcomp + ['logs', 'test', 'worker'],
                                    self.host.dcomp + ['rm-component', 'test', 'worker']])
        self.assertEqual(self.host.owned, ['worker'])

    def test_failed_command_reads_only_a_bounded_log_tail(self):
        log = self.host.directory / 'commands.log'
        with log.open('wb') as output:
            output.seek(8 * 1024 * 1024)
            output.write(b'old diagnostic\n')
        with patch.object(Path, 'read_text', side_effect=AssertionError('unbounded log read')):
            with self.assertRaisesRegex(LaunchError, 'permission denied'):
                self.host.command([sys.executable, '-c',
                    "import sys; print('permission denied', file=sys.stderr); sys.exit(1)"])

    def test_machine_api_and_component_health_are_checked(self):
        with patch.object(self.host, "command", return_value=json.dumps({"api_version": 1})):
            with self.assertRaisesRegex(LaunchError, "Machine API 2"):
                self.host.document("view", "test")
        self.host.owned = ["workers"]
        for status in [{}, {"status": "exited"}, {"status": "dead"}, {"status": "missing"},
                       {"status": "running", "health": "unhealthy"}, {"problem": "stopped"}]:
            with self.subTest(status=status), self.assertRaises(LaunchError):
                self.host.check_components({"workers": {"status": status}})
        self.host.check_components({"workers": {"status": {"status": "running", "health": "healthy"}}})

    def test_runtime_health_policy_only_tolerates_running_unhealthy_components(self):
        self.host.owned = ['worker']
        self.host.check_components({'worker': {'status': {'status': 'running', 'health': 'unhealthy'}}},
                                   allow_unhealthy=True)
        for status in [{}, {'health': 'unhealthy'}, {'status': 'exited', 'health': 'unhealthy'},
                       {'status': 'dead'}, {'status': 'missing'},
                       {'status': 'restarting', 'health': 'unhealthy'},
                       {'status': 'running', 'health': 'unhealthy', 'problem': 'lost network'}]:
            with self.subTest(status=status), self.assertRaises(LaunchError):
                self.host.check_components({'worker': {'status': status}}, allow_unhealthy=True)

    def test_unhealthy_runtime_preserves_execution_and_health_evidence_until_recovery(self):
        host = EnvironmentHost(SimpleNamespace(system='test'))
        host.directory = self.host.directory
        host.owned = ['worker']
        messages = []
        host.say = messages.append
        status = {'status': 'running', 'health': 'unhealthy', 'container_id': 'actual-container'}
        components = {'worker': {'status': status}, 'unrelated': {'status': {'status': 'dead'}}}
        docker_state = {'Running': True, 'Health': {'Status': 'unhealthy', 'FailingStreak': 3,
                                                  'Log': [{'ExitCode': 1, 'Output': 'heartbeat stale'}]}}
        with patch.object(host, 'observe', return_value=({}, components)), \
                patch.object(host, 'command', return_value=json.dumps(docker_state)) as command, \
                patch.object(host, 'cleanup_components') as cleanup:
            for _ in range(4):
                host.monitor_components()
            self.assertEqual(len(messages), 1)
            self.assertIn('execution continues', messages[0])
            command.assert_called_once_with(['docker', 'container', 'inspect', '--format', '{{json .State}}',
                                             'actual-container'], timeout=5)
            self.assertEqual(host.owned, ['worker'])
            cleanup.assert_not_called()
            status['health'] = 'starting'
            host.monitor_components()
            self.assertEqual(len(messages), 1, 'starting is not proof of health recovery')
            status['health'] = 'healthy'
            host.monitor_components()
            host.monitor_components()
            self.assertEqual(len(messages), 2)
            self.assertIn('recovered', messages[-1])
            status.update(status='exited', health='unhealthy')
            with self.assertRaisesRegex(LaunchError, 'unavailable'):
                host.monitor_components()
            cleanup.assert_not_called()
        evidence = [json.loads(line) for line in (host.directory / 'component-health.jsonl').read_text().splitlines()]
        self.assertEqual([item['status']['health'] for item in evidence], ['unhealthy', 'healthy'])
        self.assertEqual(evidence[0]['docker_state'], docker_state)
        self.assertTrue(all(item['time'] and item['component'] == 'worker' for item in evidence))

    def test_unhealthy_startup_still_requires_readiness(self):
        host = EnvironmentHost(SimpleNamespace(system='test'))
        host.directory = self.host.directory
        host.owned = ['worker']
        host.say = lambda message: None
        with patch.object(host, 'observe', return_value=({}, {
                'worker': {'status': {'status': 'running', 'health': 'unhealthy'}}})), \
                patch.object(host, 'command') as command:
            with self.assertRaisesRegex(LaunchError, 'unavailable'):
                host.wait_ready()
            command.assert_not_called()

    def test_health_diagnostic_failures_do_not_fail_execution(self):
        for error in [CommandTimeout('diagnostic timed out'), OSError('Docker unavailable'),
                      ValueError('invalid diagnostic JSON')]:
            with self.subTest(error=error):
                host = EnvironmentHost(SimpleNamespace(system='test'))
                host.directory = self.host.directory
                host.owned = ['worker']
                host.say = lambda message: None
                with patch.object(host, 'observe', return_value=({}, {'worker': {'status': {
                        'status': 'running', 'health': 'unhealthy', 'container_id': 'actual-container'}}})), \
                        patch.object(host, 'command', side_effect=error) as command, \
                        patch.object(host, 'cleanup_components') as cleanup:
                    host.monitor_components()
                    host.monitor_components()
                    command.assert_called_once()
                    cleanup.assert_not_called()
                evidence = json.loads((host.directory / 'component-health.jsonl').read_text().splitlines()[-1])
                self.assertIn(str(error), evidence['diagnostic_error'])
        host = EnvironmentHost(SimpleNamespace(system='test'))
        host.directory = self.host.directory / 'unavailable-directory'
        host.owned = ['worker']
        host.say = lambda message: None
        with patch.object(host, 'observe', return_value=({}, {'worker': {'status': {
                'status': 'running', 'health': 'unhealthy', 'container_id': 'actual-container'}}})), \
                patch.object(host, 'command', return_value='{}'), patch.object(host, 'cleanup_components') as cleanup:
            host.monitor_components()
            cleanup.assert_not_called()

    def test_busy_system_status_does_not_fail_or_clean_up_an_active_run(self):
        host = EnvironmentHost(SimpleNamespace(system="test"))
        host.directory = self.host.directory
        host.owned = ['worker']
        messages = []
        host.say = messages.append
        lock_path = host.directory / 'system.lock'
        script = host.directory / 'status.py'
        script.write_text("import fcntl, json\n"
                          f"lock = open({str(lock_path)!r}, 'a')\n"
                          "fcntl.flock(lock, fcntl.LOCK_SH)\n"
                          "print(json.dumps({'api_version': 2, 'components': ["
                          "{'name': 'worker', 'status': {'status': 'running', 'health': 'healthy'}}]}))\n")
        host.dcomp = [sys.executable, str(script)]
        command = host.command
        def quick_command(argv, **kwargs):
            self.assertEqual(kwargs['timeout'], 5)
            return command(argv, **{**kwargs, 'timeout': .15})
        with lock_path.open('a') as lock, patch.object(host, 'command', side_effect=quick_command), \
                patch.object(host, 'cleanup_components') as cleanup:
            fcntl.flock(lock, fcntl.LOCK_EX)
            host.monitor_components()
            host.monitor_components()
            self.assertEqual(len(messages), 1)
            self.assertIn('execution continues', messages[0])
            cleanup.assert_not_called()
            self.assertEqual(host.owned, ['worker'])
            fcntl.flock(lock, fcntl.LOCK_UN)
            host.monitor_components()
        self.assertIn('recovered', messages[-1])
        with patch.object(host, 'observe', return_value=({}, {'worker': {'status': {'status': 'exited'}}})):
            with self.assertRaisesRegex(LaunchError, 'unavailable'):
                host.monitor_components()

    def test_effective_connection_paths_are_frozen_with_explicit_options_first(self):
        root = self.host.directory
        with patch.dict(os.environ, {'DCOMP_STATE_ROOT': str(root / 'environment-state'),
                                     'DCOMP_RUNTIME_ROOT': str(root / 'environment-runtime')}):
            selected = ComponentHost(SimpleNamespace(system='test'))
            self.assertEqual(selected.dcomp[1:], ['--state-root', str(root / 'environment-state'),
                                                 '--runtime-root', str(root / 'environment-runtime')])
            explicit = ComponentHost(SimpleNamespace(system='test', dcomp_state_root=root / 'explicit-state',
                                                      runtime_root=root / 'explicit-runtime'))
            self.assertEqual(explicit.dcomp[1:], ['--state-root', str(root / 'explicit-state'),
                                                 '--runtime-root', str(root / 'explicit-runtime')])
        with patch.dict(os.environ, {'DCOMP_STATE_ROOT': '', 'DCOMP_RUNTIME_ROOT': '',
                                     'XDG_STATE_HOME': str(root / 'xdg')}):
            selected = ComponentHost(SimpleNamespace(system='test'))
            self.assertEqual(selected.dcomp[1:], ['--state-root', str(root / 'xdg/dcomp'),
                                                 '--runtime-root', str(root / 'xdg/dcomp/run')])


if __name__ == "__main__":
    unittest.main()
