"""Job runners must supervise parent pipes regardless of descriptor number."""
import fcntl
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import unittest

from asys_runtime.files import acquire_lock
from fixtures import PreparedQueue
from test_runtime import until

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).with_name("worker.py")


class HighDescriptorRunnerTest(unittest.TestCase):
    def setUp(self):
        if resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 2048:
            self.skipTest("Requires a descriptor above select's range")
        temporary = tempfile.TemporaryDirectory(prefix="asys-high-fd-")
        self.addCleanup(temporary.cleanup)
        self.queue = PreparedQueue(Path(temporary.name) / "queue")
        self.writer = None
        self.process = None
        self.addCleanup(self.stop)

    def close_parent(self):
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def stop(self):
        self.close_parent()
        if self.process is not None:
            self.process.communicate(timeout=8)

    def start(self, mode, *, parent_closed=False):
        self.queue.submit("worker", "job")
        (self.queue.paths("job")["directory"] / "input.json").write_text("null\n")
        state = self.queue.state("job")
        state.update(status="running", command=[sys.executable, str(WORKER), mode])
        self.queue.save(state)
        lease = acquire_lock(self.queue.directory("job") / "lease")
        reader, self.writer = os.pipe()
        try:
            high_reader = fcntl.fcntl(reader, fcntl.F_DUPFD_CLOEXEC, 2048)
        finally:
            os.close(reader)
        try:
            if parent_closed:
                self.close_parent()
            self.process = subprocess.Popen(
                [sys.executable, "-m", "asys_runtime.runner", str(self.queue.root),
                 "job", str(lease), str(high_reader)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                pass_fds=(lease, high_reader),
                env={**os.environ, "PYTHONPATH": str(ROOT)},
            )
        finally:
            os.close(high_reader)
            os.close(lease)
        self.process.stdin.write(json.dumps({"env": {}, "timeout": None}).encode())
        self.process.stdin.close()
        self.process.stdin = None

    def outcome(self):
        out, err = self.process.communicate(timeout=8)
        self.assertEqual(self.process.returncode, 0, out + err)
        return self.queue.state("job")

    def test_high_parent_descriptor_completes_normally(self):
        self.start("record")
        state = self.outcome()
        self.assertEqual(state["status"], "done", state)

    def test_high_parent_descriptor_detects_shutdown_before_launch(self):
        self.start("record", parent_closed=True)
        state = self.outcome()
        self.assertEqual(state["status"], "interrupted", state)
        self.assertFalse((self.queue.paths("job")["directory"] / "stdout.log").exists())

    def test_high_parent_descriptor_detects_shutdown_during_execution(self):
        self.start("wait")
        until(lambda: (self.queue.paths("job")["workspace"] / "started").exists()
              or self.queue.state("job")["status"] != "running")
        self.assertEqual(self.queue.state("job")["status"], "running")
        self.close_parent()
        state = self.outcome()
        self.assertEqual(state["status"], "interrupted", state)


if __name__ == "__main__":
    unittest.main()
