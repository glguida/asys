"""Native Git authoring and host mounts; no container or model launches."""
import json
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / '.host-deps'), str(ROOT / 'python'), str(ROOT / 'asys-runtime'), str(ROOT / 'asys-workers')]
from asys import flow
from asys.execution import EnvironmentHost, prepare_run


class GitWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='asys-git-host-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / 'project with spaces'
        self.workspace.mkdir()
        self.git('init', '-q')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-m', 'Base')
        self.host = EnvironmentHost(SimpleNamespace(system='fixture'))
        self.host.id, self.host.directory, workspace = prepare_run(self.root / 'runs', self.workspace)
        self.host.record = {'workspace': str(workspace)}

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.workspace), *args], check=True, capture_output=True, text=True).stdout.strip()

    def test_native_git_adds_canonical_and_matching_host_mounts(self):
        original = self.host.execution_mounts()
        self.assertNotIn(f'{self.workspace},{self.workspace},rw', original)
        self.host.prepare_git_workspaces()
        options = self.host.execution_mounts()
        trees = self.host.directory / 'worktrees'
        self.assertIn(f'{trees},/var/lib/asys/worktrees,rw', options)
        self.assertIn(f'{trees},{trees},rw', options)
        self.assertIn(f'{self.workspace},{self.workspace},rw', options)
        self.assertEqual(self.host.record['git_source_directories'], [])

    def test_linked_input_workspace_includes_its_external_git_metadata(self):
        linked = self.root / 'input checkout'
        self.git('worktree', 'add', '--detach', str(linked))
        self.host.record['workspace'] = str(linked)
        self.host.prepare_git_workspaces()
        self.assertEqual(self.host.record['git_source_directories'], [str(self.workspace / '.git')])
        self.assertIn(f'{self.workspace / ".git"},{self.workspace / ".git"},rw', self.host.execution_mounts())

    def test_git_metadata_mount_rejects_unrepresentable_paths(self):
        self.host.prepare_git_workspaces()
        self.host.record['git_source_directories'] = ['/tmp/git,metadata']
        with self.assertRaisesRegex(Exception, 'cannot contain commas'):
            self.host.execution_mounts()

    def test_native_steps_validate_without_git_worker_and_check_expressions(self):
        environment = self.root / 'environment'
        environment.mkdir()
        (environment / 'workers.json').write_text(json.dumps({'version': 1, 'name': 'fixture', 'types': {'program': {'command': ['true']}}}))
        path = self.root / 'workflow.yaml'
        text = '''asys: workflow/1
start: checkout
steps:
  checkout:
    worktree: {name: component, snapshot: true}
    next: work
  work:
    run: program
    workspace: ${checkout.path}
    next: candidate
  candidate:
    worktree: {name: integration, base: "${checkout.base}"}
    next: admit
  admit:
    merge: {commit: "${candidate.commit}", into: "${checkout.path}"}
    next: done
  done: {end: Done}
'''
        path.write_text(text)
        self.assertEqual(flow.check(flow.load_all(path), environment), [])
        path.write_text(text.replace('${checkout.path}', '${unknown.path}'))
        self.assertTrue(any('unknown name unknown' in problem['message'] for problem in flow.check(flow.load_all(path), environment)))

    def test_unknown_git_fields_and_unsafe_workspace_types_are_rejected(self):
        path = self.root / 'workflow.yaml'
        path.write_text('''asys: workflow/1
start: checkout
steps:
  checkout: {worktree: {force: true}, next: work}
  work: {run: program, workspace: 7, next: admit}
  admit: {merge: {mode: reset}, next: done}
  done: {end: Done}
''')
        messages = [problem['message'] for problem in flow.check(flow.load_all(path))]
        self.assertIn('not a key of worktree', messages)
        self.assertIn('workspace is a prepared worktree path or its expression', messages)
        self.assertIn('merge needs the full commit ID to integrate', messages)
        self.assertIn('merge or ff-only', messages)


if __name__ == '__main__':
    unittest.main()
