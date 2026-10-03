"""Stop a saved run through its existing execution controls."""
import json
import time

from asys_runtime.channel import Reader, Writer, direction_root
from asys_runtime.files import read_json
from asys_runtime.queue import Queue
from .lifecycle import LaunchError
from .runs import Runs, TERMINAL, launcher_state
from .state import state_root
from .upgrade import pending_upgrade


def cancel(args):
    directory = Runs(state_root('runs', root=args.root)).select(args.run)
    record = read_json(directory / 'run.json')
    run_id = record['id']
    owner = launcher_state(directory)
    if owner != 'running':
        if record.get('status') in TERMINAL and record.get('components_removed', False):
            return report(args, run_id, record['status'], requested=False)
        raise LaunchError('This run has no active launcher; recover its saved execution before cancelling it')
    if pending_upgrade(directory):
        raise LaunchError('This run has an unfinished upgrade; finish it before cancelling ordinary execution')
    reader = None
    after = 0
    request = None
    if record.get('kind') == 'workflow':
        root = directory / 'runtime'
        channel = direction_root(root, 'workflow', 'in')
        if not channel.is_dir():
            raise LaunchError('This workflow has no execution control channel yet')
        reader = Reader(direction_root(root, 'workflow', 'out'))
        after = max(reader.sequences(), default=0)
        request = Writer(channel).send('cancel', {'id': run_id})
    elif record.get('job_id') and record.get('environment'):
        Queue(directory / 'runtime/environments' / record['environment']).cancel(record['job_id'])
    else:
        raise LaunchError('This run has no supported execution control')
    # The owning launcher receives the result and removes its own components.
    # Read replies without advancing the shared reader's cursor or replaying logs.
    deadline = time.monotonic() + args.timeout
    while True:
        if reader is not None:
            for event in reader.read(after):
                after = event['sequence']
                if event['type'] == 'rejected' and event['data'].get('request') == request['sequence']:
                    raise LaunchError(f"Cancellation rejected: {event['data'].get('message', 'unknown reason')}")
        current = read_json(directory / 'run.json')
        if launcher_state(directory) == 'stopped':
            if current.get('status') not in TERMINAL or not current.get('components_removed', False):
                raise LaunchError('Cancellation requested, but run cleanup did not finish; inspect asys status RUN')
            return report(args, run_id, current['status'], requested=True)
        if time.monotonic() >= deadline:
            raise LaunchError('Cancellation requested; the run is still stopping. Check asys status RUN before resuming')
        time.sleep(0.05)


def report(args, run_id, status, *, requested):
    if args.json:
        print(json.dumps({'id': run_id, 'status': status, 'cancellation_requested': requested}))
    else:
        print(f"{'Stopped' if requested else 'Already stopped'} run {run_id} ({status})")
