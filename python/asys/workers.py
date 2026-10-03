"""Author named worker definitions in a project package."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys

from asys_runtime.files import read_json, write_json, write_text_atomic
from .worker_definitions import (BUILTINS, KINDS, authoring_lock, builtin_definition,
    definition_path, edit_validated,
    initial_definition, list_definitions, load_definition, scoped_path, validate_definition)
from .world_packages import resolve_package


@contextmanager
def _changes(root):
    """Restore changed files on an authoring error; leave existing assets alone."""
    originals = {}
    directories = set()
    def remember(path):
        path = Path(path)
        if path not in originals:
            originals[path] = (path.read_bytes(), path.stat().st_mode & 0o777) if path.exists() else None
            parent = path.parent
            while parent != root and not parent.exists():
                directories.add(parent)
                parent = parent.parent
    try:
        yield remember
    except BaseException:
        for path, original in reversed(originals.items()):
            if original is None:
                path.unlink(missing_ok=True)
            elif not path.exists() or path.read_bytes() != original[0]:
                write_text_atomic(path, original[0].decode('utf-8'), mode=original[1])
        for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise


def _swarm_assets(root, name, definition, remember):
    member = definition['config']['agents']['type']
    agent = member
    if definition_path(root, member).exists():
        raise ValueError(f'Swarm member type {member} already exists')
    template = resolve_package(root, 'builtin:leaderboard')['root']
    package = definition['config']['world']['package']
    files = {
        f'agents/{agent}/prompt.md': 'Pursue the supplied mission by proposing candidate artifacts.\n'
            'Use the world observation, task specification, and independent evaluator feedback.\n'
            'Do not claim success unless the evaluator has verified the required properties.\n',
    }
    for relative in ('world.json', 'view.mjs', 'component/Dockerfile', 'component/serve.py', 'component/evaluate.py'):
        files[f'{package}/{relative}'] = (template / relative).read_text(encoding='utf-8')
    # Docker repository components use lowercase names; hash the authoring name
    # so distinct case-sensitive worker names cannot silently share an image.
    import hashlib
    tag = hashlib.sha256(name.encode()).hexdigest()[:20]
    files[f'{package}/component/component.dcomp'] = f'docker asys-world-{tag}\n'
    for relative in files:
        if scoped_path(root, relative).exists():
            raise ValueError(f'Swarm asset already exists: {relative}')
    for relative, text in files.items():
        path = scoped_path(root, relative)
        remember(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, text, mode=0o644)


def arguments(argv):
    parser = argparse.ArgumentParser(prog='asys-workers', allow_abbrev=False,
        description='Create, inspect and edit project worker definitions independently of an environment.')
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('list', 'add', 'describe', 'edit'):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument('environment', type=Path, metavar='PROJECT',
            help='definitions package containing workers/, agents/ and worlds/')
        if name == 'add':
            command.add_argument('kind', choices=KINDS)
            command.add_argument('name')
            command.add_argument('--file', type=Path, help='import a version-1 JSON definition')
        elif name in {'describe', 'edit'}:
            command.add_argument('name')
        else:
            command.add_argument('--json', action='store_true')
    return parser.parse_args(argv)


def _assets(environment, definition, *, write=True, remember=lambda path: None):
    config = definition['config']
    names = []
    if definition['kind'] == 'agent' and not config.get('system'):
        names.append(config['agent'])
    elif definition['kind'] == 'senate':
        names += [member['agent'] for member in [config['princeps'], *config['senators']] if 'agent' in member]
    paths = []
    for name in names:
        directory = scoped_path(environment, f'agents/{name}')
        if directory.exists() and not directory.is_dir():
            raise ValueError(f'Agent assets must be a directory: {name}')
        prompt = scoped_path(environment, f'agents/{name}/prompt.md')
        if prompt.exists() and not prompt.is_file():
            raise ValueError(f'Agent prompt must be a file: {name}')
        paths.append((directory, prompt))
    for directory, prompt in paths:
        if write and not prompt.exists():
            remember(prompt)
        if write:
            directory.mkdir(parents=True, exist_ok=True)
        if write and not prompt.exists():
            write_text_atomic(prompt, '', mode=0o644)


def add_worker(environment, kind, name, source=None):
    # Validate untrusted input and the destination name before scaffolding.
    definition = validate_definition(read_json(source)) if source is not None else initial_definition(kind, name)
    if definition['kind'] != kind:
        raise ValueError(f'Imported definition kind must be {kind}')
    destination = definition_path(environment, name)
    with authoring_lock(environment) as root:
        if destination.exists():
            raise ValueError(f'Worker {name} already exists')
        with _changes(root) as remember:
            if kind == 'swarm' and source is None:
                _swarm_assets(root, name, definition, remember)
            _assets(root, definition, remember=remember)
            remember(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            write_json(destination, definition, mode=0o644)
    return destination


def worker_records(environment):
    definitions = list_definitions(environment)
    result = {name: {'name': name, 'kind': value['kind'], 'definition': value}
              for name, value in definitions.items()}
    for name in BUILTINS:
        if name not in result:
            definition = builtin_definition(name)
            result[name] = {'name': name, 'kind': definition['kind'], 'definition': definition, 'builtin': True}
    return dict(sorted(result.items()))


def edit_worker(environment, name):
    destination = definition_path(environment, name)
    with authoring_lock(environment) as root:
        if not destination.is_file():
            raise ValueError(f'Unknown worker: {name}')
        def validate(text):
            candidate = validate_definition(json.loads(text), root)
            _assets(root, candidate, write=False)
        with _changes(root) as remember:
            result = edit_validated(destination, validate, before_replace=lambda: remember(destination))
            _assets(root, validate_definition(json.loads(result), root), remember=remember)
    return destination


def main(argv=None):
    args = arguments(sys.argv[1:] if argv is None else argv)
    try:
        if args.command == 'add':
            print(add_worker(args.environment, args.kind, args.name, args.file))
            if args.kind == 'swarm' and args.file is None:
                print(f'Before running, configure worlds/{args.name}/component/evaluate.py and the world settings.', file=sys.stderr)
        elif args.command == 'edit':
            print(edit_worker(args.environment, args.name))
        else:
            records = worker_records(args.environment)
            if args.command == 'describe':
                if args.name not in records:
                    raise ValueError(f'Unknown worker: {args.name}')
                print(json.dumps(records[args.name], indent=2, ensure_ascii=False))
            elif args.json:
                print(json.dumps(list(records.values()), indent=2, ensure_ascii=False))
            else:
                for name, record in records.items():
                    detail = record.get('definition', {}).get('description', '')
                    kind = record['kind'] + (' (built-in)' if record.get('builtin') else '')
                    print(f'{name}\t{kind}' + (f'\t{detail}' if detail else ''))
        return 0
    except (OSError, ValueError) as error:
        print(f'asys-workers: {error}', file=sys.stderr)
        return 1
