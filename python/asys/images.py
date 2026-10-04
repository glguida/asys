"""Build environment and world images on the installed release's base images."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat

from asys_runtime import release
from asys_runtime.files import read_json, write_json, write_text_atomic
from asys_runtime.permissions import mkdir

from .lifecycle import LaunchError
from .state import state_root


def build_image(host, source, iidfile, *, contexts=None):
    """Build SOURCE's Dockerfile and return the image ID.

    FROM asys-runtime, asys-workers and asys-worlds resolve to the installed
    release, whatever those names point to in Docker. Other bases build as
    written.
    """
    dockerfile = Path(source) / 'Dockerfile'
    for legacy in release.legacy_bases(dockerfile):
        host.say(f'{dockerfile}: FROM {legacy} is the old spelling; write FROM {legacy.partition(":")[0]}')
    if contexts is None:
        contexts = _contexts(host)
    host.command(['docker', 'build', *contexts, '--iidfile', str(iidfile), str(source)],
                 timeout=None, cancellable=True)  # toolchain builds can take hours
    return Path(iidfile).read_text().strip()


def _contexts(host):
    try:
        return release.build_contexts(inspect=host.image_id)
    except release.ReleaseError as error:
        raise LaunchError(str(error)) from error


def _source_digest(source):
    """Hash context names, bytes, modes and links; never follow context symlinks."""
    digest = hashlib.sha256()
    digest.update(str(source.stat().st_mode).encode() + b'\0')
    for directory, directories, files in os.walk(source, followlinks=False):
        for name in sorted(directories + files):
            path = Path(directory) / name
            info = path.lstat()
            digest.update(json.dumps([path.relative_to(source).as_posix(), info.st_mode]).encode() + b'\0')
            if stat.S_ISLNK(info.st_mode):
                digest.update(os.readlink(path).encode() + b'\0')
            elif stat.S_ISREG(info.st_mode):
                file_digest = hashlib.sha256()
                with path.open('rb') as stream:
                    for block in iter(lambda: stream.read(128 * 1024), b''):
                        file_digest.update(block)
                digest.update(file_digest.digest())
            elif not stat.S_ISDIR(info.st_mode):
                raise LaunchError(f'Unsupported environment context entry: {path}')
        directories.sort()
    return digest.hexdigest()


def _base_images(host, source, contexts):
    bindings = dict(argument.split('=', 1) for argument in contexts if '=docker-image://' in argument)
    bases, stages = {}, set()
    text = re.sub(r'\\\r?\n', ' ', (source / 'Dockerfile').read_text())
    for line in text.splitlines():
        if not re.match(r'^\s*FROM\s', line, re.IGNORECASE):
            continue
        words = shlex.split(line, comments=True)
        if not words or words[0].upper() != 'FROM':
            continue
        reference = next((word for word in words[1:] if not word.startswith('--')), '')
        if not reference or '$' in reference:
            return None  # Let Docker resolve parameterized bases rather than guess.
        if reference not in stages and reference != 'scratch':
            resolved = bindings.get(reference, reference).removeprefix('docker-image://')
            try:
                bases[resolved] = host.image_id(resolved)
            except LaunchError:
                bases[resolved] = None  # Docker can fetch an unavailable external base.
        if len(words) >= 4 and words[-2].upper() == 'AS':
            stages.add(words[-1])
    return bases


def cached_environment(host, source, iidfile):
    """Reuse an existing environment image only for identical local build inputs."""
    source = Path(source).resolve()
    contexts = _contexts(host)
    content = _source_digest(source)
    bases = _base_images(host, source, contexts)
    if any((source / name).is_symlink() for name in ('Dockerfile', '.dockerignore', 'Dockerfile.dockerignore')):
        bases = None  # These control files can refer to unhashed content outside the context.
    cache = state_root('images/environments', root=getattr(host.args, 'root', None))

    def entry(images):
        key = hashlib.sha256(json.dumps([1, content, contexts, images], sort_keys=True).encode()).hexdigest()
        return cache / f'{key}.json'

    if bases is not None:
        try:
            image = read_json(entry(bases))['image']
            if host.image_id(image) == image:
                host.say(f'Reusing environment {host.record["environment"]} image {image[:19]}')
                write_text_atomic(iidfile, image + '\n')
                return image
        except (OSError, ValueError, KeyError, TypeError, LaunchError):
            pass  # Missing, corrupt or pruned cache entries are ordinary misses.
    host.say(f'Building environment {host.record["environment"]} from {source}')
    image = build_image(host, source, iidfile, contexts=contexts)
    if bases is not None and content == _source_digest(source):
        current = _base_images(host, source, contexts)
        # A first build may fetch a missing base. A changed existing base could
        # have moved during the build, so that result must not be cached.
        if current is not None and all(value is None or current.get(ref) == value for ref, value in bases.items()):
            mkdir(cache, parents=True, exist_ok=True)
            write_json(entry(current), {'image': image})
    return image
