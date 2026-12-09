import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SYNC = Path(__file__).resolve().parents[1] / "ansible/playbooks/files/sync.py"


class SyncRecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.local = Path(temporary.name) / "local"
        self.remote = Path(temporary.name) / "remote"
        self.local.mkdir()
        self.remote.mkdir()

    def run_sync(self, action, directory, manifest):
        result = subprocess.run(
            [sys.executable, str(SYNC), action, str(directory)],
            input=json.dumps(manifest),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_only_transferred_pending_files_are_recovered(self):
        transferred = "new\nfile"
        paths = [transferred, "missing", "changed", "directory"]
        for path in paths:
            (self.local / path).write_bytes(b"original")
        pending = self.run_sync("capture", self.local, paths)

        shutil.copyfile(self.local / transferred, self.remote / transferred)
        (self.local / transferred).write_bytes(b"local edit after interruption")
        (self.remote / "changed").write_bytes(b"remote edit after interruption")
        (self.remote / "directory").mkdir()
        (self.remote / "remote-only").write_bytes(b"original")

        self.assertEqual(self.run_sync("recover", self.remote, pending), [transferred])

    def test_symlink_targets_are_verified_without_following_them(self):
        (self.local / "matching").symlink_to("missing-target")
        (self.local / "changed").symlink_to("target")
        (self.local / "regular").write_bytes(b"expected")
        pending = self.run_sync("capture", self.local, ["matching", "changed", "regular"])

        (self.remote / "matching").symlink_to("missing-target")
        (self.remote / "changed").symlink_to("another-target")
        (self.remote / "regular").symlink_to(self.local / "regular")

        self.assertEqual(self.run_sync("recover", self.remote, pending), ["matching"])

    def test_symlinked_parent_is_never_traversed(self):
        (self.local / "directory").mkdir()
        (self.local / "directory" / "file").write_bytes(b"expected")
        pending = self.run_sync("capture", self.local, ["directory/file"])
        (self.remote / "directory").symlink_to(self.local / "directory")

        self.assertEqual(self.run_sync("recover", self.remote, pending), [])

    def test_blocked_parent_is_never_recovered_as_a_file(self):
        (self.local / "directory").mkdir()
        (self.local / "directory" / "file").write_bytes(b"expected")
        pending = self.run_sync("capture", self.local, ["directory/file"])
        (self.remote / "directory").write_bytes(b"expected")

        self.assertEqual(self.run_sync("recover", self.remote, pending), [])
