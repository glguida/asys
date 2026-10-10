"""Additional host bind mounts supplied at launch and saved with the run."""
from pathlib import Path, PurePosixPath
import posixpath


INTERNAL = ('/var/lib/asys', '/var/lib/asys-bpmn', '/opt/asys', '/etc/asys', '/run/dcomp')


def resolve_mounts(values, *, occupied=()):
    if not isinstance(values, list):
        raise ValueError('Mounts must be a list')
    targets = [PurePosixPath(path) for path in (*INTERNAL, *occupied)]
    result = []
    for value in values:
        if not isinstance(value, dict) or set(value) != {'source', 'target', 'mode'}:
            raise ValueError('Each mount requires source, target and mode')
        if any(not isinstance(item, str) or not item or ',' in item or '\0' in item
               for item in value.values()):
            raise ValueError('Mount fields must be nonempty strings without commas or NUL')
        if value['mode'] not in {'ro', 'rw'}:
            raise ValueError('Mount mode must be ro or rw')
        if not value['target'].startswith('/'):
            raise ValueError('Mount target must be an absolute container path')
        target = PurePosixPath(posixpath.normpath('/' + value['target'].lstrip('/')))
        if any(target.is_relative_to(other) or other.is_relative_to(target) for other in targets):
            raise ValueError(f'Mount target overlaps another mount or an ASYS/dcomp internal path: {target}')
        try:
            source = Path(value['source']).expanduser().resolve(strict=True)
        except OSError as error:
            raise ValueError(f'Mount source is unavailable: {value["source"]}: {error}') from error
        if ',' in str(source):
            raise ValueError('Mount source cannot contain commas (dcomp mount syntax)')
        targets.append(target)
        result.append({'source': str(source), 'target': str(target), 'mode': value['mode']})
    return result


def parse_mounts(values):
    mounts = []
    for value in values:
        parts = value.split(',')
        if len(parts) != 3:
            raise ValueError('Use --mount SOURCE,TARGET,ro|rw')
        mounts.append(dict(zip(('source', 'target', 'mode'), parts)))
    return resolve_mounts(mounts)
