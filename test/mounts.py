"""Host mount validation and an optional real dcomp workflow/resume check."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / '.host-deps'), str(ROOT / 'python'), str(ROOT / 'asys-runtime'), str(ROOT / 'asys-workers')]
from asys.execution import EnvironmentHost, prepare_run
from asys.mounts import parse_mounts
from asys.run import arguments


class MountTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='asys-mount-')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'reference files'
        self.source.mkdir()
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()

    def test_relative_source_is_saved_as_absolute_and_modes_survive_reload(self):
        source = os.path.relpath(self.source)
        mounts = arguments(['env', 'workflow.yaml', '--mount', f'{source},/references,ro',
                            '--mount', f'{self.workspace},/cache,rw']).mount
        host = EnvironmentHost(SimpleNamespace(system='test'))
        _, host.directory, workspace = prepare_run(self.root / 'runs', self.workspace)
        host.record = json.loads(json.dumps({'workspace': str(workspace), 'mounts': mounts}))
        self.assertEqual(mounts[0]['source'], str(self.source))
        self.assertIn(f'{self.source},/references,ro', host.execution_mounts())
        self.assertIn(f'{self.workspace},/cache,rw', host.execution_mounts())
        self.source.rmdir()
        with self.assertRaisesRegex(Exception, 'source is unavailable'):
            host.execution_mounts()

    def test_bad_modes_missing_sources_and_target_collisions_are_rejected(self):
        bad = [f'{self.source},/extra', f'{self.source},/extra,read',
               f'{self.root / "absent"},/extra,ro', f'{self.source},relative,ro',
               f'{self.source},/etc/asys,ro', f'{self.source},/run/dcomp,ro',
               f'{self.source},/,ro', f'{self.source},/else/../var/lib/asys/workspace,rw']
        for mount in bad:
            with self.subTest(mount=mount), self.assertRaises(ValueError):
                parse_mounts([mount])
        for second in ['/extra', '/extra/child']:
            with self.subTest(second=second), self.assertRaisesRegex(ValueError, 'overlaps'):
                parse_mounts([f'{self.source},/extra,ro', f'{self.workspace},{second},rw'])

    def test_old_records_without_mounts_keep_existing_behavior(self):
        host = EnvironmentHost(SimpleNamespace(system='test'))
        _, host.directory, workspace = prepare_run(self.root / 'runs', self.workspace)
        host.record = {'workspace': str(workspace)}
        self.assertEqual(host.execution_mounts().count('--bind'), 3)

    @unittest.skipUnless(os.environ.get('ASYS_MOUNT_TEST_IMAGE'), 'Set ASYS_MOUNT_TEST_IMAGE for the real dcomp check')
    def test_real_workflow_enforces_modes_and_resumes_with_saved_mounts(self):
        (self.source / 'input.txt').write_text('reference data')
        cache = self.root / 'cache'
        cache.mkdir()
        environment = self.root / 'environment'
        environment.mkdir()
        (environment / 'component.dcomp').write_text(f'docker {os.environ["ASYS_MOUNT_TEST_IMAGE"]}\n')
        (environment / 'workers.json').write_text(json.dumps({'version': 1, 'name': 'mount-check',
            'types': {'program': {'command': ['/opt/asys/asys-workers/tools/asys-program']}}}))
        program = '''import errno, json, os
from pathlib import Path
source = Path('/references/input.txt')
assert source.read_text() == 'reference data'
try:
    source.write_text('not allowed')
except OSError as error:
    assert error.errno == errno.EROFS, error
else:
    raise AssertionError('Read-only mount allowed a write')
attempt = Path('/cache/attempt')
if not attempt.exists():
    attempt.write_text('first run')
    raise SystemExit(17)
assert attempt.read_text() == 'first run'
attempt.write_text('resumed')
Path(os.environ['ASYS_RESULT']).write_text(json.dumps({'ro': True, 'rw': True, 'resumed': True}))
'''
        workflow = self.root / 'workflow.yaml'
        # JSON is also valid YAML; keep the embedded command literal.
        workflow.write_text(json.dumps({'asys': 'workflow/1', 'start': 'check', 'output': '${check}',
            'steps': {'check': {'run': 'program', 'args': ['python3', '-c', program], 'next': 'done'},
                      'done': {'end': 'Mounts checked'}}}))
        system = self.root / 'system.dcomp'
        system.write_text('system mount-check\n')
        dcomp = ['dcomp', '--state-root', str(self.root / 'dcomp'), '--runtime-root', str(self.root / 'proxy')]
        def run(command):
            return subprocess.run(command, capture_output=True, text=True, timeout=120)
        def succeeds(command):
            result = run(command)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return result
        succeeds(['dcomp', 'init', str(self.root / 'dcomp')])
        succeeds([*dcomp, 'up', str(system)])
        try:
            state = self.root / 'state'
            launcher = [sys.executable, str(ROOT / 'tools/asys-run')]
            first = run([*launcher, str(environment), str(workflow), '--workspace', str(self.workspace),
                '--root', str(state), '--system', 'mount-check', '--dcomp-state-root', str(self.root / 'dcomp'),
                '--runtime-root', str(self.root / 'proxy'), '--mount', f'{self.source},/references,ro',
                '--mount', f'{cache},/cache,rw'])
            self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
            self.assertEqual((cache / 'attempt').read_text(), 'first run', first.stdout + first.stderr)
            record_path, = (state / 'runs').glob('*/run.json')
            record = json.loads(record_path.read_text())
            self.assertEqual([mount['mode'] for mount in record['mounts']], ['ro', 'rw'])
            resumed = succeeds([*launcher, '--root', str(state), '--resume', record['id']])
            self.assertEqual(json.loads(resumed.stdout), {'ro': True, 'rw': True, 'resumed': True})
            self.assertEqual((cache / 'attempt').read_text(), 'resumed')
            self.assertEqual((self.source / 'input.txt').read_text(), 'reference data')
            saved = json.loads(record_path.read_text())
            self.assertEqual(saved['mounts'], record['mounts'])
            self.assertEqual(saved['status'], 'completed')
        finally:
            succeeds([*dcomp, 'down', 'mount-check'])


if __name__ == '__main__':
    unittest.main()
