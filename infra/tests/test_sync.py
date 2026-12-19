import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


INFRA = Path(__file__).resolve().parents[1]
SYNC = INFRA / "ansible/playbooks/files/sync.py"


class SyncTests(unittest.TestCase):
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

    def git(self, *args, index=None):
        environment = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        if index is not None:
            environment["GIT_INDEX_FILE"] = str(index)
        return subprocess.check_output(["git", *args], cwd=self.local, env=environment)

    def test_snapshot_excludes_local_session_keys_and_terraform_workspace_files(self):
        playbook = yaml.safe_load((INFRA / "ansible/playbooks/sync.yml").read_text())
        task = next(task for task in playbook[0]["tasks"] if task["name"] == "Add the working tree to the snapshot index")
        argv = task["ansible.builtin.command"]["argv"]

        self.git("init", "--quiet")
        for name in (
            "infra/.amis/operation.json",
            "infra/.amis/123456789012/us-east-2.json",
            "infra/config.local.json",
            "infra/config.local.json.abc123.tmp",
            "infra/.sessions/zen/client_key",
            "infra/terraform/terraform.tfstate.d/zen/terraform.tfstate",
            "infra/terraform/terraform.tfstate.d/zen/sidecar",
            "infra/terraform/bootstrap/terraform.tfstate.d/zen/terraform.tfstate",
            "infra/terraform/bootstrap/terraform.tfstate.d/zen/sidecar",
            "infra/terraform/main.tf",
        ):
            path = self.local / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()

        for ignore_rules in (False, True):
            with self.subTest(ignore_rules=ignore_rules):
                paths = ["infra/terraform/main.tf"]
                if ignore_rules:
                    for name in (".gitignore", "terraform/.gitignore"):
                        shutil.copyfile(INFRA / name, self.local / "infra" / name)
                        paths.append(f"infra/{name}")

                index = self.local.parent / "snapshot.index"
                self.git("read-tree", "--empty", index=index)
                self.git(*argv[1:], index=index)
                self.assertEqual(self.git("ls-files", index=index).decode().splitlines(), sorted(paths))

    def test_stage_uses_the_captured_tree_after_checkout_changes(self):
        self.git("init", "--quiet")
        self.git("config", "core.filemode", "true")
        self.git("config", "core.symlinks", "true")
        (self.local / ".gitignore").write_text("ignored\n")
        (self.local / ".gitattributes").write_text("*.sh text eol=crlf\n")
        (self.local / "parent").mkdir()
        script = self.local / "parent/script.sh"
        script.write_bytes(b"#!/bin/sh\r\nprintf original\r\n")
        script.chmod(0o755)
        (self.local / "edited").write_bytes(b"original")
        (self.local / "link").symlink_to("original-target")
        self.git("add", "--all")

        baseline = self.git("write-tree").strip().decode()
        real_index = (self.local / ".git/index").read_bytes()
        index = self.local.parent / "snapshot.index"
        self.git("read-tree", baseline, index=index)
        script.write_bytes(b"#!/bin/sh\r\nprintf captured\r\n")
        (self.local / "edited").write_bytes(b"captured")
        (self.local / "untracked\nfile").write_bytes(b"untracked")
        (self.local / "ignored").write_bytes(b"ignored")
        self.git("add", "--all", index=index)
        tree = self.git("write-tree", index=index).strip().decode()
        self.assertNotEqual(tree, baseline)

        outside = self.local.parent / "outside"
        outside.mkdir()
        (outside / "script.sh").write_bytes(b"outside the checkout")
        shutil.rmtree(self.local / "parent")
        (self.local / "parent").symlink_to(outside, target_is_directory=True)
        (self.local / "edited").write_bytes(b"edited after capture")
        (self.local / "untracked\nfile").unlink()
        (self.local / "link").unlink()
        (self.local / "link").symlink_to("changed-target")

        snapshot = self.local.parent / "checkout"
        result = subprocess.run(
            [sys.executable, str(SYNC), "stage", str(self.local), tree, str(snapshot)],
            capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        paths = [".gitattributes", ".gitignore", "edited", "link", "parent/script.sh", "untracked\nfile"]
        self.assertEqual(result.stdout, b"".join(os.fsencode(path) + b"\0" for path in paths))
        self.assertEqual((self.local / ".git/index").read_bytes(), real_index)
        self.assertEqual((snapshot / "parent/script.sh").read_bytes(), b"#!/bin/sh\nprintf captured\n")
        self.assertEqual((snapshot / "parent/script.sh").stat().st_mode & 0o777, 0o755)
        self.assertEqual((snapshot / "edited").read_bytes(), b"captured")
        self.assertEqual((snapshot / "edited").stat().st_mode & 0o777, 0o644)
        self.assertEqual((snapshot / "link").readlink(), Path("original-target"))
        self.assertEqual((snapshot / "untracked\nfile").read_bytes(), b"untracked")
        self.assertFalse((snapshot / "ignored").exists())

        pending = self.run_sync("capture", snapshot, paths)
        self.assertEqual(list(pending), paths)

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
