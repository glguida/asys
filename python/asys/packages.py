"""Compile project definitions and workflow extensions into a saved run.

Environments supply executable programs and shared resources. A project supplies
named worker definitions, role assets and worlds. Neither source is mutated.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

from asys_runtime.files import write_json, validate_name
from .worker_definitions import BUILTINS, builtin_definition, definition_command, list_definitions, scoped_path

DEFINITIONS = '/opt/asys/definitions'
EXTENSIONS = '/opt/asys/workflow-extensions'
IGNORED = {'.git', 'node_modules', '__pycache__', '.venv', '.agents', '.codex'}


def copy_assets(source, destination):
    """Copy regular assets only; reject links rather than snapshot external files."""
    source, destination = Path(source), Path(destination)
    for current, directories, files in os.walk(source, followlinks=False):
        current = Path(current)
        directories[:] = sorted(name for name in directories if name not in IGNORED)
        for name in [*directories, *files]:
            path = current / name
            if path.is_symlink():
                raise ValueError(f'Package assets must not use symlinks: {path}')
        target = destination / current.relative_to(source)
        target.mkdir(parents=True, exist_ok=True)
        for name in files:
            path = current / name
            if not path.is_file():
                raise ValueError(f'Package assets must be regular files: {path}')
            shutil.copy2(path, target / name)


def compile_bindings(config, definitions):
    """Merge project workers with environment programs, rejecting collisions."""
    result = deepcopy(config)
    workers = list_definitions(definitions)
    for name, value in workers.items():
        previous = result['types'].get(name)
        command = definition_command(name)
        if previous and previous['command'] != command:
            raise ValueError(f'Project worker {name} conflicts with an environment program')
        result['types'][name] = {**(previous or {}), 'command': command,
            'env': {**(previous or {}).get('env', {}), 'ASYS_DEFINITIONS_DIR': DEFINITIONS}}
    for name, value in workers.items():
        if value['kind'] != 'swarm':
            continue
        member = value['config']['agents']['type']
        if member in workers:
            raise ValueError(f'Swarm member {member} conflicts with a project worker; use a member prompt or environment program')
        if member in result['types']:
            continue
        scoped_path(definitions, f'agents/{member}/prompt.md', existing=True)
        result['types'][member] = {'command': ['/opt/asys/asys-workers/tools/asys-swarm-agent', '--agent', member],
                                  'env': {'ASYS_DEFINITIONS_DIR': DEFINITIONS}}
    return result


def snapshot_definitions(source, directory, config, required=()):
    destination = Path(directory) / 'definitions'
    destination.mkdir()
    for name in ('workers', 'agents', 'worlds'):
        path = scoped_path(source, name)
        if path.exists():
            if not path.is_dir():
                raise ValueError(f'{name} must be a directory')
            copy_assets(path, destination / name)
    for name in set(required) & set(BUILTINS):
        if name not in config['types'] and not (destination / 'workers' / f'{name}.json').exists():
            (destination / 'workers').mkdir(exist_ok=True)
            write_json(destination / 'workers' / f'{name}.json', builtin_definition(name))
    result = compile_bindings(config, destination)
    bindings = Path(directory) / 'worker-bindings'
    bindings.mkdir()
    write_json(bindings / 'workers.json', result)
    return result


def extension_source(base, specification):
    """Validate a local extension declaration and resolve its entry point."""
    if not isinstance(specification, dict) or set(specification) - {'source', 'entry', 'workers'}:
        raise ValueError('Extension declares source, workers and optional entry')
    source = specification.get('source')
    workers = specification.get('workers')
    if not isinstance(source, str) or not source.strip() or '\0' in source:
        raise ValueError('Extension source must be a nonempty local path')
    if (not isinstance(workers, list) or not workers or not all(isinstance(worker, str) for worker in workers)
            or len(set(workers)) != len(workers)):
        raise ValueError('Extension workers must be a nonempty list of unique worker names')
    for worker in workers:
        validate_name('extension worker', worker)
    path = Path(base) / Path(source).expanduser()
    if path.is_symlink():
        raise ValueError('Extension source must not use symlinks')
    path = path.resolve(strict=True)
    if path.is_file():
        if 'entry' in specification or path.suffix not in {'.mjs', '.js', '.ts', '.cjs'}:
            raise ValueError('A file extension source must be JavaScript or TypeScript and has no entry field')
        return path.parent, path.name, True
    if not path.is_dir():
        raise ValueError('Extension source must be a file or package directory')
    entry = specification.get('entry', 'index.mjs')
    entry_path = scoped_path(path, entry, existing=True)
    if entry_path.suffix not in {'.mjs', '.js', '.ts', '.cjs'}:
        raise ValueError('Extension entry must be JavaScript or TypeScript')
    manifest = path / 'package.json'
    if manifest.exists():
        package = json.loads(manifest.read_text())
        if package.get('dependencies') and not (path / 'package-lock.json').is_file():
            raise ValueError('Extension dependencies require package-lock.json')
    return path, str(entry), False


def snapshot_extensions(document, base, directory):
    """Scope extension bindings to their declaring workflow file."""
    destination = Path(directory) / 'workflow-extensions'
    for key, file in document['files'].items():
        bindings = {}
        for name, specification in file['data'].get('extensions', {}).items():
            source, entry, single = extension_source(Path(base) / Path(key).parent, specification)
            identity = hashlib.sha256((key + '\0' + name).encode()).hexdigest()[:24]
            target = destination / identity
            target.mkdir(parents=True)
            if single:
                shutil.copy2(source / entry, target / entry)
            else:
                copy_assets(source, target)
            for worker in specification['workers']:
                bindings.setdefault(worker, []).append(f'{EXTENSIONS}/{identity}/{entry}')
        file['extensions'] = bindings


def extension_image(host, base):
    """Install saved extension packages in a derived environment image."""
    source = host.directory / 'workflow-extensions'
    if not source.is_dir():
        return base
    build = host.directory / 'extension-image-context'
    build.mkdir(exist_ok=True)
    if not (build / 'extensions').exists():
        copy_assets(source, build / 'extensions')
    user = host.command(['docker', 'image', 'inspect', '--format', '{{.Config.User}}', base]).strip() or 'root'
    if not re.fullmatch(r'[A-Za-z0-9_.:-]+', user):
        raise ValueError('Environment image has an invalid user')
    # BuildKit interprets bare sha256 IDs as registry names in FROM. Pin a
    # deterministic local reference to the image ID before deriving the image.
    reference = f'asys-workflow-base:{hashlib.sha256(base.encode()).hexdigest()}'
    host.command(['docker', 'tag', base, reference])
    lines = [f'FROM {reference}', 'USER root', f'COPY extensions/ {EXTENSIONS}/']
    for package in sorted(source.iterdir()):
        if (package / 'package-lock.json').is_file():
            lines.append(f'RUN cd {EXTENSIONS}/{package.name} && npm ci --omit=dev')
    lines += [f'RUN chmod -R a+rX {EXTENSIONS}', f'USER {user}']
    (build / 'Dockerfile').write_text('\n'.join(lines) + '\n')
    from .images import build_image
    return build_image(host, build, host.directory / 'extension-image')
