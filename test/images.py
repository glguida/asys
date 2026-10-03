"""Environment images are rebuilt only when local build inputs change."""
from pathlib import Path
import json
import os
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT / 'asys-runtime')]
from asys.images import cached_environment
from asys.lifecycle import LaunchError


class EnvironmentImageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'env'
        self.source.mkdir()
        (self.source / 'Dockerfile').write_text('FROM asys-workers\nCOPY . /environment\n')
        (self.source / 'skill.md').write_text('Original skill')
        self.images = {'asys-workers:release': 'sha256:base'}
        self.builds, self.messages = [], []
        self.host = SimpleNamespace(args=SimpleNamespace(root=self.root / 'state'),
                                    record={'environment': 'tools'}, image_id=self.inspect,
                                    say=self.messages.append, command=self.command)
        self.iid = self.root / 'environment-image'
        self.contexts = ['--build-context', 'asys-workers=docker-image://asys-workers:release']
        patcher = patch('asys.images.release.build_contexts', side_effect=lambda **_: list(self.contexts))
        patcher.start()
        self.addCleanup(patcher.stop)

    def inspect(self, reference):
        if reference not in self.images:
            raise LaunchError('Unavailable image')
        return self.images[reference]

    def command(self, command, **options):
        self.builds.append(command)
        image = f'sha256:environment-{len(self.builds)}'
        self.images[image] = image
        Path(command[command.index('--iidfile') + 1]).write_text(image)

    def build(self):
        return cached_environment(self.host, self.source, self.iid)

    def test_unchanged_environment_reuses_image_across_runs_without_docker_build(self):
        image = self.build()
        self.iid = self.root / 'another-run-image'
        os.utime(self.source / 'skill.md', None)
        self.assertEqual(self.build(), image)
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.iid.read_text().strip(), image)
        self.assertTrue(self.messages[-1].startswith('Reusing environment'))

    def test_contents_modes_names_and_deletions_invalidate_environment_image(self):
        first = self.build()
        (self.source / 'skill.md').write_text('Updated skill')
        second = self.build()
        (self.source / 'skill.md').chmod(0o755)
        third = self.build()
        (self.source / 'skill.md').rename(self.source / 'other.md')
        fourth = self.build()
        (self.source / 'other.md').unlink()
        fifth = self.build()
        self.assertEqual(len({first, second, third, fourth, fifth}), 5)

    def test_changed_base_image_and_installed_release_invalidate_image(self):
        first = self.build()
        self.images['asys-workers:release'] = 'sha256:updated-base'
        second = self.build()
        self.contexts[-1] = 'asys-workers=docker-image://asys-workers:new-release'
        self.images['asys-workers:new-release'] = 'sha256:new-base'
        third = self.build()
        self.assertEqual(len({first, second, third}), 3)

    def test_pruned_image_and_corrupt_cache_rebuild(self):
        first = self.build()
        del self.images[first]
        second = self.build()
        entry = next((self.root / 'state/images/environments').glob('*.json'))
        entry.write_text('{incomplete')
        third = self.build()
        self.assertEqual(len({first, second, third}), 3)

    def test_context_links_are_hashed_without_reading_external_targets(self):
        external = self.root / 'private'
        external.write_text('First external contents')
        (self.source / 'link').symlink_to(external)
        first = self.build()
        external.write_text('Changed external contents')
        self.assertEqual(self.build(), first)
        (self.source / 'link').unlink()
        (self.source / 'link').symlink_to('different-target')
        self.assertNotEqual(self.build(), first)

    def test_multistage_external_bases_invalidate_but_stage_aliases_are_not_images(self):
        (self.source / 'Dockerfile').write_text('FROM debian:bookworm AS tools\nRUN echo "unbalanced\nFROM asys-workers\nCOPY --from=tools /tools /tools\n')
        self.images['debian:bookworm'] = 'sha256:debian-1'
        first = self.build()
        self.images['debian:bookworm'] = 'sha256:debian-2'
        self.assertNotEqual(self.build(), first)
        self.assertEqual(len(self.builds), 2)

    def test_first_build_fetches_external_base_then_reuses_image(self):
        (self.source / 'Dockerfile').write_text('FROM debian:bookworm\nCOPY . /environment\n')
        original = self.host.command
        def fetch(command, **options):
            original(command, **options)
            self.images['debian:bookworm'] = 'sha256:fetched'
        self.host.command = fetch
        first = self.build()
        self.assertEqual(self.build(), first)
        self.assertEqual(len(self.builds), 1)

    def test_parameterized_base_builds_without_unverified_image_reuse(self):
        (self.source / 'Dockerfile').write_text('ARG BASE=debian:bookworm\nFROM ${BASE}\n')
        self.assertNotEqual(self.build(), self.build())

    def test_failed_build_never_publishes_cache_entry(self):
        def fail(*args, **kwargs):
            raise LaunchError('Build failed')
        self.host.command = fail
        with self.assertRaisesRegex(LaunchError, 'Build failed'):
            self.build()
        self.assertFalse((self.root / 'state/images/environments').exists())

    def test_source_change_during_build_is_not_cached(self):
        original = self.host.command
        def change(command, **options):
            original(command, **options)
            (self.source / 'skill.md').write_text('Changed during build')
        self.host.command = change
        self.build()
        self.assertFalse((self.root / 'state/images/environments').exists())


if __name__ == '__main__':
    unittest.main()
