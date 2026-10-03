"""Run preparation keeps project behavior separate from environment software."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'python'), str(ROOT/'asys-runtime'), str(ROOT/'asys-workers')]
from asys import flow
from asys.packages import compile_bindings, extension_image, extension_source, snapshot_definitions, snapshot_extensions
from asys.worker_definitions import ensure_environment
from asys.workers import add_worker
from asys.execution import worker_kinds
from asys.world_host import swarm_definitions


class PackageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root/'project'
        self.project.mkdir()
        self.environment = ensure_environment(self.root/'environment')
        self.config = json.loads((self.environment/'workers.json').read_text())
        self.run = self.root/'run'
        self.run.mkdir()

    def test_same_worker_package_combines_with_two_environments_without_mutating_either(self):
        for kind, name in [('agent','writer'), ('goal','repair'), ('senate','review'), ('swarm','search')]:
            add_worker(self.project, kind, name)
        prompt = self.project/'agents/writer/prompt.md'
        prompt.write_text('Original role instructions')
        original = deepcopy(self.config)
        first = snapshot_definitions(self.project, self.run, self.config)
        alternate = deepcopy(self.config)
        alternate['name'] = 'another-environment'
        alternate['types']['compiler'] = {'command': ['/usr/bin/cc']}
        second = compile_bindings(alternate, self.project)
        self.assertEqual(first['types']['writer'], second['types']['writer'])
        self.assertEqual(self.config, original)
        self.assertNotIn('compiler', first['types'])
        self.assertNotIn('workers.json', [p.name for p in self.project.iterdir()])
        self.assertEqual(worker_kinds(self.run/'definitions', first)['review'], 'senate')
        self.assertEqual(set(swarm_definitions(self.run/'definitions', first)), {'search'})
        prompt.write_text('Changed role instructions')
        self.assertEqual((self.run/'definitions/agents/writer/prompt.md').read_text(), 'Original role instructions')
        self.assertTrue((self.run/'definitions/worlds/search/component/evaluate.py').is_file())

    def test_called_workflow_extensions_resolve_relative_to_that_file_and_remain_scoped(self):
        add_worker(self.project, 'agent', 'writer')
        (self.project/'nested').mkdir()
        extension = self.project/'nested/plugin'
        extension.mkdir()
        (extension/'index.mjs').write_text("export default function(pi) {}\n")
        (extension/'helper.mjs').write_text('export const original = true;')
        (self.project/'nested/child.yaml').write_text('''asys: workflow/1
extensions:
  checks: {source: ./plugin, workers: [writer]}
start: work
steps:
  work: {run: writer, input: {request: Check}, next: done}
  done: {end: work}
''')
        source = self.project/'workflow.yaml'
        source.write_text('''asys: workflow/1
start: child
steps:
  child: {call: nested/child.yaml, input: {request: Check}, next: done}
  done: {end: child}
''')
        workflow = flow.load_all(source)
        self.assertEqual(flow.check(workflow, self.environment), [])
        artifact = flow.resolved(workflow)
        snapshot_extensions(artifact, source.parent, self.run)
        self.assertEqual(artifact['files']['workflow.yaml']['extensions'], {})
        path = artifact['files']['nested/child.yaml']['extensions']['writer'][0]
        self.assertTrue(path.startswith('/opt/asys/workflow-extensions/'))
        package = next((self.run/'workflow-extensions').iterdir())
        (extension/'helper.mjs').write_text('Changed')
        self.assertEqual((package/'helper.mjs').read_text(), 'export const original = true;')

    def test_extension_packages_require_locked_dependencies_and_build_from_saved_sources(self):
        package = self.project/'plugin'
        package.mkdir()
        (package/'index.mjs').write_text('export default function(pi) {}')
        (package/'package.json').write_text('{"dependencies":{"library":"1.2.3"}}')
        spec = {'source':'plugin', 'workers':['writer']}
        with self.assertRaisesRegex(ValueError, 'package-lock'):
            extension_source(self.project, spec)
        (package/'package-lock.json').write_text('{"lockfileVersion":3}')
        artifact = {'files': {'main.yaml': {'data': {'extensions': {'checks': spec}}}}}
        snapshot_extensions(artifact, self.project, self.run)
        (package/'index.mjs').write_text('Changed after run preparation')
        calls = []
        def command(argv, **kwargs):
            if argv[:3] == ['docker', 'image', 'inspect']:
                return 'node'
            if argv[:2] == ['docker', 'tag']:
                self.assertEqual(argv[2], 'sha256:base')
                return ''
            calls.append(argv)
            Path(argv[argv.index('--iidfile')+1]).write_text('sha256:overlay')
        host = SimpleNamespace(directory=self.run, command=command, say=lambda _: None, image_id=lambda _: 'sha256:base')
        from unittest.mock import patch
        with patch('asys.images.release.build_contexts', return_value=[]):
            self.assertEqual(extension_image(host, 'sha256:base'), 'sha256:overlay')
        build = self.run/'extension-image-context'
        self.assertIn('npm ci --omit=dev', (build/'Dockerfile').read_text())
        self.assertEqual(next((build/'extensions').glob('*/index.mjs')).read_text(), 'export default function(pi) {}')
        self.assertEqual(calls[0][:2], ['docker','build'])

    def test_workflow_builtin_fallback_is_saved_only_when_required(self):
        config = snapshot_definitions(self.project, self.run, self.config, required={'goal'})
        self.assertEqual(worker_kinds(self.run/'definitions', config)['goal'], 'goal')
        self.assertNotIn('simple', config['types'])
        self.assertFalse((self.project/'workers').exists())

    def test_extensions_reject_invalid_workers_entries_and_assets(self):
        plugin = self.project/'plugin'
        plugin.mkdir()
        (plugin/'index.mjs').write_text('export default function(pi) {}')
        for spec in ({'source':'plugin','workers':[]}, {'source':'plugin','workers':['writer','writer']},
                     {'source':'plugin','workers':['writer'],'entry':'../escape.mjs'},
                     {'source':'missing','workers':['writer']}):
            with self.subTest(spec=spec), self.assertRaises((ValueError, OSError)):
                extension_source(self.project, spec)
        add_worker(self.project,'agent','writer')
        (self.project/'agents/writer/external').symlink_to(self.environment, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlinks'):
            snapshot_definitions(self.project, self.run, self.config)


if __name__ == '__main__':
    unittest.main()
