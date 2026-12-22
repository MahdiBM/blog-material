import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from infra.ansible import maintenance
from infra.ansible.playbooks.filter_plugins.session_ownership import builder_workspace_arch, builder_workspace_id


CONTEXT = {"account": "123456789012", "region": "us-east-2", "profile": "test"}
X86_ID = "abc123def456"
ARM_ID = "012345abcdef"
X86_WORKSPACE = f"ami-builder-x86-{X86_ID}"
ARM_WORKSPACE = f"ami-builder-arm-{ARM_ID}"
ATTEMPTS = {
    "x86_64": {"workspace": X86_WORKSPACE, "build_id": X86_ID},
    "arm64": {"workspace": ARM_WORKSPACE, "build_id": ARM_ID},
}


class OperationTests(unittest.TestCase):
    def setUp(self):
        self.infra = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.directory = self.infra / ".amis"
        self.path = self.directory / "operation.json"

    def legacy(self, **changes):
        return {
            **CONTEXT, "owner": socket.gethostname(), "pid": os.getpid(),
            "workspace": f"ami-x86-{X86_ID}", "build_id": X86_ID, "started_at": "2026-12-19T18:49:00+00:00",
            **changes,
        }

    def write_record(self, operation):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.path.write_text(json.dumps(operation))
        self.path.chmod(0o600)

    def test_workspace_parsing(self):
        for name, arch, build_id in (
            (X86_WORKSPACE, "x86_64", X86_ID), (f"ami-x86-{X86_ID}", "x86_64", X86_ID),
            (ARM_WORKSPACE, "arm64", ARM_ID), (f"ami-arm-{ARM_ID}", "arm64", ARM_ID),
            (None, None, None), (f"../{X86_WORKSPACE}", None, None), (X86_WORKSPACE.upper(), None, None),
        ):
            with self.subTest(name=name):
                self.assertEqual(builder_workspace_arch(name), arch)
                self.assertEqual(builder_workspace_id(name), build_id)

    def test_legacy_operation_can_be_read_deactivated_and_cleared(self):
        old = self.legacy()
        self.write_record(old)
        name = old["workspace"]
        self.assertEqual(maintenance.read_operations(self.infra), {name: {**old, "active": True}})
        maintenance.deactivate_operation(self.infra, X86_ID)
        operation = maintenance.read_operations(self.infra)[name]
        maintenance.require_inactive(operation)
        self.assertEqual(operation, {**old, "active": False})
        maintenance.finish_operation(self.infra, X86_ID)
        self.assertEqual(maintenance.read_operations(self.infra), {})
        self.assertFalse(self.path.exists())

    def test_reservation_preserves_context_and_private_permissions(self):
        self.assertEqual(maintenance.read_operations(self.infra), {})
        self.assertFalse(self.directory.exists())
        maintenance.record_operations(self.infra, {**CONTEXT, "temporary_workspace": True}, ATTEMPTS)
        for path, mode in ((self.directory, 0o700), (self.path, 0o600), (self.directory / "operation.lock", 0o600)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
        operations = maintenance.read_operations(self.infra)
        self.assertEqual(set(operations), {X86_WORKSPACE, ARM_WORKSPACE})
        for info in ATTEMPTS.values():
            with self.subTest(workspace=info["workspace"]):
                entry = operations[info["workspace"]]
                for key, value in {**CONTEXT, **info, "pid": os.getpid(), "owner": socket.gethostname(),
                                   "active": True, "temporary_workspace": True}.items():
                    self.assertEqual(entry[key], value)
        with self.assertRaisesRegex(maintenance.MaintenanceError, "recover the previous AMI build"):
            maintenance.record_operations(self.infra, CONTEXT, {"arm64": ATTEMPTS["arm64"]})
        maintenance.finish_operation(self.infra, "000000000000")
        self.assertEqual(maintenance.read_operations(self.infra), operations)

    def test_concurrent_worker_edits_preserve_the_unresolved_attempt(self):
        maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        start = Barrier(2, timeout=10)

        def edit(action, build_id):
            start.wait()
            action(self.infra, build_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            inactive = executor.submit(edit, maintenance.deactivate_operation, X86_ID)
            finished = executor.submit(edit, maintenance.finish_operation, ARM_ID)
            inactive.result(timeout=10)
            finished.result(timeout=10)
        operations = maintenance.read_operations(self.infra)
        self.assertEqual(set(operations), {X86_WORKSPACE})
        self.assertFalse(operations[X86_WORKSPACE]["active"])

    def test_concurrent_processes_clear_independent_inactive_attempts(self):
        maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        for info in ATTEMPTS.values():
            maintenance.deactivate_operation(self.infra, info["build_id"])
        start = Barrier(2, timeout=10)

        def finish(build_id):
            start.wait()
            subprocess.run(
                [sys.executable, "-B", "-c", "import sys; from pathlib import Path; "
                 "from infra.ansible.maintenance import finish_operation; finish_operation(Path(sys.argv[1]), sys.argv[2])",
                 str(self.infra), build_id],
                cwd=Path(__file__).resolve().parents[2], check=True, timeout=10,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = [executor.submit(finish, build_id) for build_id in (X86_ID, ARM_ID)]
            first.result(timeout=15)
            second.result(timeout=15)
        self.assertEqual(maintenance.read_operations(self.infra), {})

    def test_inactive_attempt_allows_recovery_while_its_sibling_is_running(self):
        maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        maintenance.deactivate_operation(self.infra, X86_ID)
        operations = maintenance.read_operations(self.infra)
        maintenance.require_inactive(operations[X86_WORKSPACE])
        self.assertIn("inactive", maintenance.describe_operation(operations[X86_WORKSPACE]))
        with self.assertRaisesRegex(maintenance.MaintenanceError, "still running"):
            maintenance.require_inactive(operations[ARM_WORKSPACE])

    def test_uncertain_activity_blocks_takeover(self):
        operation = self.legacy()
        with patch.object(maintenance.os, "kill", side_effect=ProcessLookupError):
            maintenance.require_inactive(operation)
        with patch.object(maintenance.os, "kill", side_effect=PermissionError):
            with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify whether"):
                maintenance.require_inactive(operation)
        foreign = self.legacy(owner=f"other-{socket.gethostname()}")
        self.write_record(foreign)
        with patch.object(maintenance.os, "kill") as kill:
            with self.assertRaisesRegex(maintenance.MaintenanceError, "its host"):
                maintenance.finish_operation(self.infra, X86_ID)
            with self.assertRaisesRegex(maintenance.MaintenanceError, "build controller"):
                maintenance.deactivate_operation(self.infra, X86_ID)
            self.assertEqual(maintenance.read_operations(self.infra)[foreign["workspace"]], {**foreign, "active": True})
        kill.assert_not_called()

    def test_dead_controller_waits_for_the_recorded_child_group_to_stop(self):
        maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(10)"], start_new_session=True) as child:
            try:
                maintenance.record_process_group(self.infra, X86_ID, child.pid)
                operation = maintenance.read_operations(self.infra)[X86_WORKSPACE]
                self.assertEqual(operation["process_group"], child.pid)
                with patch.object(maintenance.os, "kill", side_effect=ProcessLookupError):
                    with self.assertRaisesRegex(maintenance.MaintenanceError, "process group .* still running"):
                        maintenance.require_inactive(operation)
                with self.assertRaisesRegex(maintenance.MaintenanceError, "process group .* still running"):
                    maintenance.deactivate_operation(self.infra, X86_ID)
            finally:
                child.terminate()
                child.wait(timeout=5)
        with patch.object(maintenance.os, "kill", side_effect=ProcessLookupError):
            maintenance.require_inactive(operation)
            with patch.object(maintenance.os, "killpg", side_effect=PermissionError):
                with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify whether builder process group"):
                    maintenance.require_inactive(operation)
        maintenance.deactivate_operation(self.infra, X86_ID)
        operations = maintenance.read_operations(self.infra)
        self.assertNotIn("process_group", operations[X86_WORKSPACE])
        self.assertFalse(operations[X86_WORKSPACE]["active"])
        self.assertTrue(operations[ARM_WORKSPACE]["active"])

    def test_process_group_registration_requires_a_matching_active_attempt(self):
        with self.assertRaisesRegex(maintenance.MaintenanceError, "missing build"):
            maintenance.record_process_group(self.infra, X86_ID, 100)
        maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        with patch.object(maintenance.socket, "gethostname", return_value="another-host"):
            with self.assertRaisesRegex(maintenance.MaintenanceError, "build controller"):
                maintenance.record_process_group(self.infra, X86_ID, 100)
        with self.assertRaisesRegex(maintenance.MaintenanceError, "invalid builder process group"):
            maintenance.record_process_group(self.infra, X86_ID, True)
        maintenance.record_process_group(self.infra, X86_ID, 100)
        with patch.object(maintenance.os, "killpg") as killpg:
            maintenance.record_process_group(self.infra, X86_ID, 100)
            killpg.assert_not_called()
            with self.assertRaisesRegex(maintenance.MaintenanceError, "different build"):
                maintenance.record_process_group(self.infra, ARM_ID, 100)
            with self.assertRaisesRegex(maintenance.MaintenanceError, "process group .* still running"):
                maintenance.record_process_group(self.infra, X86_ID, 101)
            self.assertEqual(maintenance.read_operations(self.infra)[X86_WORKSPACE]["process_group"], 100)
            killpg.side_effect = ProcessLookupError
            maintenance.record_process_group(self.infra, X86_ID, 101)
            self.assertEqual(maintenance.read_operations(self.infra)[X86_WORKSPACE]["process_group"], 101)
            maintenance.deactivate_operation(self.infra, X86_ID)
        with self.assertRaisesRegex(maintenance.MaintenanceError, "active build"):
            maintenance.record_process_group(self.infra, X86_ID, 100)

    def test_invalid_reservations_leave_no_operation(self):
        duplicate = {**ATTEMPTS, "arm64": {"workspace": f"ami-arm-{X86_ID}", "build_id": X86_ID}}
        mismatched_arch = {"arm64": ATTEMPTS["x86_64"]}
        for attempts in ({}, duplicate, mismatched_arch, {"x86_64": {"workspace": X86_WORKSPACE}}):
            with self.subTest(attempts=attempts):
                with self.assertRaisesRegex(maintenance.MaintenanceError, "valid builder identities"):
                    maintenance.record_operations(self.infra, CONTEXT, attempts)
                self.assertFalse(self.path.exists())

    def test_corrupt_and_partial_records_are_preserved(self):
        for record in (
            self.legacy(workspace=X86_WORKSPACE + "/../default"), self.legacy(pid=True),
            self.legacy(started_at="2026-12-19"), self.legacy(temporary_workspace="true"),
            self.legacy(build_id=ARM_ID), self.legacy(attempts={}), self.legacy(attempts=ATTEMPTS),
            self.legacy(process_group=0), self.legacy(process_group="10"), self.legacy(process_group=10, active=False),
            {key: value for key, value in self.legacy().items() if key != "owner"},
        ):
            with self.subTest(record=record):
                self.write_record(record)
                contents = self.path.read_bytes()
                with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify interrupted maintenance"):
                    maintenance.read_operations(self.infra)
                with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify interrupted maintenance"):
                    maintenance.finish_operation(self.infra, X86_ID)
                self.assertEqual(self.path.read_bytes(), contents)
        self.path.write_text(json.dumps(self.legacy())[:-1] + ',"pid":999}')
        with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify interrupted maintenance"):
            maintenance.read_operations(self.infra)

    def test_symbolic_link_locations_and_insecure_records_are_rejected(self):
        target = self.infra / "target"
        target.mkdir(mode=0o700)
        self.directory.symlink_to(target, target_is_directory=True)
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        self.assertEqual(list(target.iterdir()), [])
        self.directory.unlink()
        self.directory.mkdir(mode=0o700)
        self.path.symlink_to(target / "operation.json")
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.read_operations(self.infra)
        self.path.unlink()
        self.write_record(self.legacy())
        self.path.chmod(0o644)
        with self.assertRaisesRegex(maintenance.MaintenanceError, "private file"):
            maintenance.read_operations(self.infra)
        self.path.chmod(0o600)
        (self.directory / "operation.lock").symlink_to(target / "operation.lock")
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.finish_operation(self.infra, X86_ID)
        self.assertFalse((target / "operation.lock").exists())

    def test_atomic_replacement_failure_keeps_old_operation_and_cleans_temporary_file(self):
        maintenance.record_operations(self.infra, CONTEXT, ATTEMPTS)
        old = maintenance.read_operations(self.infra)
        with patch.object(maintenance.os, "replace", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(maintenance.MaintenanceError, "write failed"):
                maintenance.finish_operation(self.infra, X86_ID)
        self.assertEqual(maintenance.read_operations(self.infra), old)
        self.assertEqual(set(self.directory.iterdir()), {self.path, self.directory / "operation.lock"})
