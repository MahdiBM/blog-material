import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from infra.ansible import maintenance, session


CONTEXT = {"account": "123456789012", "region": "us-east-2", "profile": "test"}
ATTEMPT = "abc123def456"
BUILDER = f"ami-builder-x86-{ATTEMPT}"
RATES = {
    "builders": {
        "x86_64": {"instance_type": "c7i.large", "hourly_price_usd": "0.08925"},
        "arm64": {"instance_type": "c7g.large", "hourly_price_usd": "0.0723"},
    },
    "gp3_monthly_usd_per_gib": "0.08", "ipv4_hourly_usd": "0.005", "snapshot": "0.05",
}


def plan(*build, active=None, delete=(), destroy=False, pending=None):
    return {
        "destroy": destroy, "build": list(build), "reasons": [], "snapshots": [], "retained_snapshot_bytes": {}, "pending": pending,
        "sources": {} if destroy else {"x86_64": "ami-a", "arm64": "ami-b"}, "root_volume_size_gib": 16,
        "delete": list(delete), "active": active or {}, "inputs": {},
    }


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        infra = Path(temp.name)
        self.enterContext(patch.multiple(
            session, INFRA=infra, TERRAFORM=infra / "terraform", WORKSPACES=infra / "terraform/terraform.tfstate.d",
            SESSIONS=infra / ".sessions", LOCKS=infra / ".sessions/.locks",
        ))
        self.enterContext(patch.dict(os.environ, TF_CLI_ARGS="", TF_CLI_ARGS_apply="", TF_CLI_ARGS_destroy=""))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.images = self.enterContext(patch.object(session, "Images", autospec=True)).return_value
        self.images.state.return_value = {"pending": None}
        self.images.retire.return_value = self.images.recover.return_value = None
        self.rates = self.enterContext(patch.object(session, "read_playbook_result", return_value=RATES))
        self.enterContext(patch.object(session, "prepare"))
        self.enterContext(patch.object(session, "check_bootstrap"))
        self.play = self.enterContext(patch.object(session, "playbook"))

    def test_only_full_terraform_operations_maintain_images(self):
        for options in (["-refresh-only"], ["--help"], ["-target=foo"], ["plan.tfplan"], ["--", "saved"]):
            with self.subTest(options=options):
                self.assertFalse(maintenance.terraform_options("bootstrap", options)[0])
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.terraform_options("bootstrap", ["--destroy"])
        with patch.dict(os.environ, TF_CLI_ARGS="-auto-approve"):
            self.assertEqual(maintenance.terraform_options("bootstrap", []), (True, False))
        with patch.dict(os.environ, TF_CLI_ARGS_apply="-target=anything"):
            self.assertFalse(maintenance.terraform_options("bootstrap", ["-auto-approve"])[0])
        explicit = ["-var-file", "file with spaces", "-no-color", "-auto-approve"]
        self.assertEqual(maintenance.terraform_options("bootstrap", explicit), (True, True))
        self.assertEqual(maintenance.terraform_options("bootstrap", [*explicit, "-auto-approve=false"]), (True, False))

    def test_missing_configuration_cannot_remove_images(self):
        bootstrap = session.TERRAFORM / "bootstrap"
        bootstrap.mkdir(parents=True)
        (session.INFRA / "config.json").write_bytes((Path(__file__).resolve().parents[1] / "config.json").read_bytes())
        with self.assertRaisesRegex(ValueError, "alerts_email"):
            session.run("bootstrap", ["--", "-auto-approve"])
        self.play.assert_not_called()
        self.images.plan.assert_not_called()

    def test_bootstrap_with_only_an_alerts_email_builds_both_images(self):
        (session.INFRA / "config.json").write_bytes((Path(__file__).resolve().parents[1] / "config.json").read_bytes())
        (session.INFRA / "config.local.json").write_text('{"bootstrap":{"alerts_email":"test@example.org"}}')
        self.rates.side_effect = [CONTEXT, RATES]
        self.images.plan.side_effect = [plan("x86_64", "arm64"), plan("arm64"), plan()]
        with patch.object(subprocess, "run"), patch.object(session, "build_image") as build:
            session.run("bootstrap", ["--", "-auto-approve"])
        self.assertEqual([call.args[3] for call in build.call_args_list], ["x86_64", "arm64"])
        self.images.retire.assert_not_called()

    def test_unbootstrap_does_not_need_launch_configuration(self):
        bootstrap = session.TERRAFORM / "bootstrap"
        bootstrap.mkdir(parents=True)
        config = session.INFRA / "config.json"
        local = session.INFRA / "config.local.json"
        defaults = (Path(__file__).resolve().parents[1] / "config.json").read_bytes()
        configurations = {
            "missing local settings": (defaults, None),
            "missing defaults": (None, b"{}"),
            "null email": (defaults, b'{"bootstrap":{"alerts_email":null}}'),
            "invalid toolchains": (
                defaults, b'{"bootstrap":{"alerts_email":"alerts@example.org"},"additional_swift_toolchains":false}',
            ),
            "invalid local JSON": (defaults, b"{"),
            "invalid defaults JSON": (b"{", b"{}"),
        }
        self.rates.return_value = CONTEXT
        self.images.plan.return_value = plan(destroy=True)
        commands = self.enterContext(patch.object(subprocess, "run", autospec=True))
        read_config = self.enterContext(patch.object(session, "read_config", wraps=session.read_config))
        self.enterContext(patch.dict(
            os.environ, TF_VAR_alerts_email="", TF_VAR_monthly_budget_usd="0", TF_VAR_additional_budget_alerts_usd="invalid",
        ))
        for case, (base, override) in configurations.items():
            with self.subTest(case=case):
                for path, contents in ((config, base), (local, override)):
                    if contents is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(contents)
                self.rates.reset_mock()
                self.play.reset_mock()
                self.images.plan.reset_mock()
                commands.reset_mock()
                session.run("unbootstrap", [])
                self.rates.assert_called_once_with(
                    "check-bootstrap", "bench_context_file", bootstrap_action="check-sessions", bench_known_session_names=[],
                )
                self.play.assert_called_once_with("check-bootstrap", [], bootstrap_action="unbootstrap")
                self.images.plan.assert_called_once_with(destroy=True)
                initial, destroy = commands.call_args_list
                self.assertEqual(initial.args[0], ["terraform", "init", "-input=false", "-lockfile=readonly"])
                self.assertEqual(destroy.args[0], ["terraform", "destroy"])
                self.assertEqual(destroy.kwargs["cwd"], bootstrap)
                env = destroy.kwargs["env"]
                self.assertEqual(env["TF_VAR_alerts_email"], "unbootstrap@destroy.invalid")
                self.assertEqual(env["TF_VAR_monthly_budget_usd"], "1")
                self.assertEqual(env["TF_VAR_additional_budget_alerts_usd"], "[]")
                self.assertEqual(config.read_bytes() if config.exists() else None, base)
                self.assertEqual(local.read_bytes() if local.exists() else None, override)
        read_config.assert_not_called()

    def test_noop_skips_approval_ssh_and_builders(self):
        self.images.plan.return_value = plan()
        self.images.plan.return_value["retained_snapshot_bytes"] = {"x86_64": 7 * 1024**3, "arm64": 6 * 1024**3}
        session.reconcile_images(CONTEXT, False, "self-ip")
        self.play.assert_not_called()
        self.images.begin.assert_not_called()
        self.rates.assert_called_once()
        self.assertEqual(self.rates.call_args.kwargs["image_architectures"], [])
        self.assertIn("$0 build cost", self.out.getvalue())
        self.assertIn("~$0.6500/month for 13.00 GiB measured", self.out.getvalue())
        self.assertNotIn("checkip", self.out.getvalue())

    def test_deletion_requires_consent_even_when_no_builder_runs(self):
        retiring = plan(destroy=True, delete=["ami-old"])
        self.images.plan.return_value = retiring
        with patch("sys.stdin", io.StringIO("")), self.assertRaisesRegex(maintenance.MaintenanceError, "terminal"):
            session.reconcile_images(CONTEXT, False, None, destroy=True)
        self.images.retire.assert_not_called()
        self.play.reset_mock()
        session.reconcile_images(CONTEXT, True, None, destroy=True)
        self.images.retire.assert_called_once_with(retiring)
        self.rates.assert_not_called()
        self.play.assert_called_once_with("check-bootstrap", [], bootstrap_action="unbootstrap")

    def test_builds_one_at_a_time_and_rechecks_before_replacing_old_images(self):
        initial = plan("x86_64", "arm64", active={"x86_64": "ami-old"}, delete=["ami-old"])
        second = plan("arm64", active={"x86_64": "ami-new"}, delete=["ami-old"])
        ready = plan(active={"x86_64": "ami-new", "arm64": "ami-arm"})
        retiring = {**ready, "delete": ["ami-old"]}
        self.images.plan.side_effect = [initial, second, retiring, ready]
        with patch.object(session, "build_image") as build:
            session.reconcile_images(CONTEXT, True, "192.0.2.1/32")
        self.assertEqual(build.call_args_list, [
            call(self.images, CONTEXT, current, arch, RATES["builders"][arch], "192.0.2.1/32")
            for current, arch in ((initial, "x86_64"), (second, "arm64"))
        ])
        self.images.retire.assert_called_once_with(retiring)
        self.assertIn("~5 min running and ~13 min stopped", self.out.getvalue())
        self.assertIn("~$1.1000/month for 22 GiB estimated", self.out.getvalue())
        self.assertNotIn("checkip", self.out.getvalue())

    def test_one_rebuild_includes_stopped_disk_time_and_the_retained_snapshot(self):
        current = plan("arm64", active={"x86_64": "ami-keep"})
        current["retained_snapshot_bytes"] = {"x86_64": 11875123200}
        rates = {**RATES, "snapshot": "0.06", "gp3_monthly_usd_per_gib": "0.12"}
        with patch.object(maintenance, "datetime") as clock:
            clock.now.return_value = session.datetime(2026, 12, 19, tzinfo=session.UTC)
            maintenance.preview(CONTEXT, current, rates, "self-ip")
        self.assertIn("Estimated build cost · ~$0.0072", self.out.getvalue())
        self.assertIn("~$1.3236/month for 11.06 GiB measured + 11 GiB estimated", self.out.getvalue())

    def builder_record(self):
        self.images.begin.return_value = {"mode": "builder", "id": "ami-a", "build_id": ATTEMPT}
        return {"instance_id": "i-build", "image": self.images.begin.return_value}

    def ready_builder(self, name):
        record = self.builder_record()
        folder = session.directory(name)
        folder.mkdir(parents=True)
        (folder / "image-ready.json").write_text(json.dumps({"instance_id": record["instance_id"], "build_id": ATTEMPT}))
        return record

    def test_capture_reports_the_wait_and_the_verified_image_after_cleanup(self):
        record = self.ready_builder(BUILDER)
        self.images.capture.return_value = {"image_id": "ami-new", "snapshot_id": "snap-new"}
        initial = plan("x86_64")
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, record, record, None]),
        ):
            session.build_image(self.images, CONTEXT, initial, "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.images.publish.assert_called_once_with("x86_64", initial, ATTEMPT)
        self.images.clear_uncaptured.assert_not_called()
        self.assertIsNone(maintenance.read_operation(session.INFRA))
        output = self.out.getvalue()
        self.assertLess(output.index("waiting for AWS"), output.index("Cleaning up temporary builder"))
        self.assertLess(output.index("Cleaning up temporary builder"), output.index("x86_64 AMI ready · ami-new · snapshot snap-new"))

    def test_capture_failure_cleans_up_before_any_publication(self):
        self.images.capture.side_effect = session.ImageError("snapshot timed out")
        self.images.clear_uncaptured.return_value = False
        for arch, name in (("x86_64", BUILDER), ("arm64", f"ami-builder-arm-{ATTEMPT}")):
            with self.subTest(arch=arch):
                self.play.reset_mock()
                self.images.begin.reset_mock()
                record = self.ready_builder(name)
                initial = plan(arch)
                with (
                    patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
                    patch.object(session, "session_record", side_effect=[None, record, record, None]),
                    self.assertRaisesRegex(session.ImageError, "timed out"),
                ):
                    session.build_image(self.images, CONTEXT, initial, arch, RATES["builders"][arch], "self-ip")
                self.images.begin.assert_called_once_with(arch, initial, ATTEMPT, name)
                launch, cleanup = self.play.call_args_list
                self.assertEqual(launch.args, ("up", [], name))
                self.assertTrue(launch.kwargs["bench_builder"])
                self.assertEqual(launch.kwargs["bench_options"]["session_name"], name)
                self.assertEqual(launch.kwargs["bench_options"]["hours"], "1")
                self.assertEqual(launch.kwargs["bench_options"]["market"], "on-demand")
                self.assertEqual(cleanup, call("down", [], name, bench_preflight_only=False))
                operation = maintenance.read_operation(session.INFRA)
                self.assertEqual(operation["workspace"], name)
                self.assertEqual(operation["build_id"], ATTEMPT)
                maintenance.finish_operation(session.INFRA, ATTEMPT)
        self.images.publish.assert_not_called()
        self.assertNotIn("AMI ready", self.out.getvalue())
        self.assertIn("Builder cleanup leaves any AMI and snapshot in place.", self.err.getvalue())

    def test_setup_failure_clears_records_after_verified_builder_cleanup(self):
        record = self.builder_record()
        setup_failure = subprocess.CalledProcessError(2, "ansible-playbook up")
        self.play.side_effect = [setup_failure, None]

        def clear_uncaptured(build_id, *, workspace):
            self.assertEqual(workspace, BUILDER)
            self.assertEqual(build_id, ATTEMPT)
            self.assertEqual(maintenance.read_operation(session.INFRA)["build_id"], build_id)
            self.assertEqual(self.play.call_args, call("down", [], BUILDER, bench_preflight_only=False))
            return True

        self.images.clear_uncaptured.side_effect = clear_uncaptured
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, record, None]),
            self.assertRaises(subprocess.CalledProcessError) as raised,
        ):
            session.build_image(self.images, CONTEXT, plan("x86_64"), "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.assertIs(raised.exception, setup_failure)
        self.assertIsNone(maintenance.read_operation(session.INFRA))
        self.images.clear_uncaptured.assert_called_once_with(ATTEMPT, workspace=BUILDER)
        self.images.capture.assert_not_called()
        self.images.publish.assert_not_called()

    def test_unconfirmed_builder_cleanup_preserves_the_build_records(self):
        record = self.builder_record()
        self.play.side_effect = [subprocess.CalledProcessError(2, "ansible-playbook up"),
                                 subprocess.CalledProcessError(2, "ansible-playbook down")]
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, record]),
            self.assertRaisesRegex(session.SessionError, "Cleanup of builder .* is unconfirmed"),
        ):
            session.build_image(self.images, CONTEXT, plan("x86_64"), "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.assertEqual(maintenance.read_operation(session.INFRA)["build_id"], ATTEMPT)
        self.images.clear_uncaptured.assert_not_called()
        self.images.capture.assert_not_called()
        self.images.publish.assert_not_called()

    def test_failed_aws_check_preserves_the_operation_and_the_original_error(self):
        setup_failure = subprocess.CalledProcessError(2, "ansible-playbook up")
        self.play.side_effect = setup_failure
        self.images.clear_uncaptured.side_effect = session.ImageError("Cannot list snapshots")
        with patch.object(session.secrets, "token_hex", return_value=ATTEMPT), self.assertRaises(subprocess.CalledProcessError) as raised:
            session.build_image(self.images, CONTEXT, plan("x86_64"), "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.assertIs(raised.exception, setup_failure)
        self.assertEqual(maintenance.read_operation(session.INFRA)["build_id"], ATTEMPT)
        self.assertIn("Cannot list snapshots", self.err.getvalue())
        self.assertIn("make bootstrap", self.err.getvalue())

    def test_preflight_failure_does_not_leave_a_build_operation(self):
        self.images.begin.side_effect = session.ImageError("AMI state changed after preflight")
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            self.assertRaisesRegex(session.ImageError, "AMI state changed after preflight"),
        ):
            session.build_image(self.images, CONTEXT, plan("x86_64"), "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.assertIsNone(maintenance.read_operation(session.INFRA))
        self.play.assert_not_called()

    def test_successful_playbook_without_cleanup_confirmation_never_captures(self):
        record = self.builder_record()
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, record, record, None]),
            self.assertRaisesRegex(session.SessionError, "Cleanup was not confirmed"),
        ):
            session.build_image(self.images, CONTEXT, plan("x86_64"), "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.images.capture.assert_not_called()
        self.images.publish.assert_not_called()
        self.assertEqual(self.play.call_args, call("down", [], BUILDER, bench_preflight_only=False))

    def builder_workspace(self):
        state = session.state_file(BUILDER)
        state.parent.mkdir(parents=True)
        state.write_text(json.dumps({"version": 4, "resources": [], "outputs": {}}))
        backup = state.with_suffix(".tfstate.backup")
        backup.write_text("previous state")
        return state, backup

    def test_new_build_never_reuses_a_workspace_with_old_backups(self):
        state, backup = self.builder_workspace()
        with patch.object(session.secrets, "token_hex", return_value=ATTEMPT), self.assertRaisesRegex(session.SessionError, "already uses"):
            session.build_image(self.images, CONTEXT, plan("x86_64"), "x86_64", RATES["builders"]["x86_64"], "self-ip")
        self.play.assert_not_called()
        self.assertTrue(state.is_file())
        self.assertEqual(backup.read_text(), "previous state")

    def test_new_builder_releases_its_empty_workspace_only_after_verified_teardown(self):
        state, backup = self.builder_workspace()
        maintenance.record_operation(session.INFRA, {**CONTEXT, "temporary_workspace": True}, BUILDER, ATTEMPT)

        def delete_workspace(command, *, cwd, env, check):
            self.play.assert_called_once_with("down", [], BUILDER, bench_preflight_only=False)
            self.assertEqual(command, ["terraform", "workspace", "delete", BUILDER])
            self.assertEqual(cwd, session.TERRAFORM)
            self.assertTrue(check)
            self.assertEqual(env["TF_WORKSPACE"], "default")
            self.assertNotIn("TF_CLI_ARGS", env)
            self.assertNotIn("TF_CLI_ARGS_workspace", env)
            state.unlink()
            backup.unlink()
            state.parent.rmdir()

        with patch.dict(os.environ, TF_CLI_ARGS="-force", TF_CLI_ARGS_workspace="-force"), patch.object(
            session.subprocess, "run", side_effect=delete_workspace,
        ):
            session.down_builder(BUILDER)
        self.assertFalse(state.parent.exists())
        self.assertEqual(maintenance.read_operation(session.INFRA)["build_id"], ATTEMPT)

    def test_workspace_removal_is_scoped_to_verified_new_builders(self):
        state, backup = self.builder_workspace()
        with patch.object(session.subprocess, "run") as command:
            maintenance.record_operation(session.INFRA, CONTEXT, BUILDER, ATTEMPT)
            session.down_builder(BUILDER)
            maintenance.finish_operation(session.INFRA, ATTEMPT)
            maintenance.record_operation(session.INFRA, {**CONTEXT, "temporary_workspace": True}, BUILDER, ATTEMPT)
            self.play.side_effect = subprocess.CalledProcessError(2, "ansible")
            with self.assertRaises(subprocess.CalledProcessError):
                session.down_builder(BUILDER)
            self.play.side_effect = None
            (state.parent / "unexpected").touch()
            with self.assertRaisesRegex(maintenance.MaintenanceError, "Unexpected files"):
                session.down_builder(BUILDER)
            command.assert_not_called()
        self.assertTrue(state.is_file())
        self.assertEqual(backup.read_text(), "previous state")

    def test_builder_locks_do_not_accumulate_per_attempt(self):
        with session.lock(f"session-{BUILDER}"):
            maintenance.record_operation(session.INFRA, CONTEXT, BUILDER, ATTEMPT)
            self.assertTrue(session.overview_records()[BUILDER]["busy"])
        for name in ("ami-builder-arm-012345abcdef", "ami-arm-012345abcdef"):
            with self.subTest(name=name), session.lock(f"session-{name}"):
                self.assertEqual([path.name for path in session.LOCKS.iterdir()], ["builder"])

    def test_named_teardown_finishes_only_a_verified_uncaptured_build(self):
        for cleared in (False, True):
            with self.subTest(cleared=cleared):
                if not maintenance.read_operation(session.INFRA):
                    maintenance.record_operation(session.INFRA, CONTEXT, BUILDER, ATTEMPT)
                record = self.builder_record()
                self.images.clear_uncaptured.return_value = cleared
                self.images.clear_uncaptured.reset_mock()
                with (
                    patch.object(os, "kill", side_effect=ProcessLookupError),
                    patch.object(session, "session_record", side_effect=[record, None]),
                ):
                    session.run("down", ["--name", BUILDER])
                self.assertEqual(self.play.call_args, call("down", [], BUILDER, bench_preflight_only=False))
                self.images.clear_uncaptured.assert_called_once_with(ATTEMPT, workspace=BUILDER)
                self.assertEqual(maintenance.read_operation(session.INFRA) is None, cleared)
        self.images.recover.assert_not_called()
        self.images.retire.assert_not_called()

    def test_named_teardown_rejects_active_or_mismatched_builds_and_preserves_failed_cleanup(self):
        maintenance.record_operation(session.INFRA, CONTEXT, BUILDER, ATTEMPT)
        record = self.builder_record()
        with patch.object(session, "session_record", return_value=record):
            with self.assertRaisesRegex(maintenance.MaintenanceError, "still running"):
                session.run("down", ["--name", BUILDER])
            with patch.object(os, "kill", side_effect=ProcessLookupError):
                record["region"] = "us-west-1"
                with self.assertRaisesRegex(session.SessionError, "does not match"):
                    session.run("down", ["--name", BUILDER])
                self.play.assert_not_called()
                record["region"] = CONTEXT["region"]
                self.play.side_effect = subprocess.CalledProcessError(1, "down")
                with self.assertRaises(subprocess.CalledProcessError):
                    session.run("down", ["--name", BUILDER])
        self.images.clear_uncaptured.assert_not_called()
        self.assertEqual(maintenance.read_operation(session.INFRA)["build_id"], ATTEMPT)

    def test_recovery_refuses_a_different_instance_even_when_the_workspace_matches(self):
        pending = {"workspace": BUILDER, "build_id": ATTEMPT, "instance_id": "i-other", "phase": "creating"}
        with (
            patch.object(session, "session_record", return_value=self.builder_record()),
            self.assertRaisesRegex(session.SessionError, "does not match"),
        ):
            session.recover_image(self.images, CONTEXT, pending)
        self.play.assert_not_called()
        self.images.recover.assert_not_called()

    def test_recovery_requires_stopped_owner_and_explicit_choice_even_with_auto_approve(self):
        name = f"ami-x86-{ATTEMPT}"
        session.directory(name).mkdir(parents=True)
        cleanup = self.enterContext(patch.object(session, "down_builder"))
        maintenance.record_operation(session.INFRA, CONTEXT, name, ATTEMPT)
        pending = {"phase": "candidate", "build_id": ATTEMPT, "workspace": name, "started_at": "today"}
        self.images.plan.return_value = plan(pending=pending)
        with self.assertRaisesRegex(maintenance.MaintenanceError, "still running"):
            session.reconcile_images(CONTEXT, True, "self-ip")
        with (
            patch.object(os, "kill", side_effect=ProcessLookupError),
            patch("sys.stdin", io.StringIO("0\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
            self.assertRaisesRegex(maintenance.MaintenanceError, "cancelled"),
        ):
            session.reconcile_images(CONTEXT, True, "self-ip")
        self.play.assert_called_once_with("down", [], name, bench_preflight_only=True)
        cleanup.assert_not_called()
        self.assertEqual(maintenance.read_operation(session.INFRA)["build_id"], ATTEMPT)
        self.images.recover.assert_not_called()
        with (
            patch.object(os, "kill", side_effect=ProcessLookupError),
            patch("sys.stdin", io.StringIO("1\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
        ):
            session.recover_image(self.images, CONTEXT, pending)
        cleanup.assert_called_once_with(name)
        self.images.recover.assert_called_once_with(ATTEMPT, discard=None)
        self.assertIsNone(maintenance.read_operation(session.INFRA))
        self.assertIn("Type 1 to verify the pending AMI", self.err.getvalue())
        self.assertIn("Any other input cancels.", self.err.getvalue())
        self.assertNotIn("delete", self.err.getvalue())
        self.assertIn(ATTEMPT, self.out.getvalue())
        self.assertNotIn(f"Type {ATTEMPT}", self.err.getvalue())

    def test_recovery_distinguishes_a_build_record_from_a_remaining_builder(self):
        pending = {"phase": "planned", "build_id": ATTEMPT, "workspace": BUILDER, "started_at": "today"}
        with patch("sys.stdin", io.StringIO("")), self.assertRaisesRegex(maintenance.MaintenanceError, "interactive terminal"):
            session.recover_image(self.images, CONTEXT, pending)
        self.images.recover.assert_not_called()
        with patch("sys.stdin", io.StringIO("1\n")) as stdin, patch.object(stdin, "isatty", return_value=True):
            session.recover_image(self.images, CONTEXT, pending)
        self.assertIn("Type 1 to clear the interrupted build record", self.err.getvalue())
        self.assertNotIn("clean up the builder", self.err.getvalue())
        self.play.assert_not_called()
        self.images.recover.assert_called_once_with(ATTEMPT, discard=None)

    def test_recovery_keeps_the_image_only_on_an_explicit_one(self):
        pending = {"phase": "creating", "build_id": ATTEMPT, "workspace": BUILDER, "started_at": "today"}
        for response in ("", "\n", "0\n", "1", "01\n", "1 \n", "yes\n", f"{ATTEMPT}\n", f"discard {ATTEMPT}\n"):
            with (
                self.subTest(response=response),
                patch("sys.stdin", io.StringIO(response)) as stdin,
                patch.object(stdin, "isatty", return_value=True),
                self.assertRaisesRegex(maintenance.MaintenanceError, "cancelled"),
            ):
                session.recover_image(self.images, CONTEXT, pending)
        self.images.recover.assert_not_called()
        self.assertNotIn("Type 0", self.err.getvalue())
        with patch("sys.stdin", io.StringIO("1\n")) as stdin, patch.object(stdin, "isatty", return_value=True):
            session.recover_image(self.images, CONTEXT, pending)
        self.images.recover.assert_called_once_with(ATTEMPT, discard=None)

    def test_deletion_only_recovery_never_interprets_one_as_authorization_to_delete(self):
        for destroy, phase in ((True, "creating"), (False, "discarding")):
            with self.subTest(destroy=destroy, phase=phase):
                pending = {"phase": phase, "build_id": ATTEMPT, "workspace": BUILDER, "started_at": "today"}
                self.images.recover.reset_mock()
                with (
                    patch("sys.stdin", io.StringIO("1\n0\n")) as stdin,
                    patch.object(stdin, "isatty", return_value=True),
                ):
                    with self.assertRaisesRegex(maintenance.MaintenanceError, "cancelled"):
                        session.recover_image(self.images, CONTEXT, pending, destroy=destroy)
                    self.images.recover.assert_not_called()
                    session.recover_image(self.images, CONTEXT, pending, destroy=destroy)
                self.images.recover.assert_called_once_with(ATTEMPT, discard=pending)
        self.assertNotIn("Type 1", self.err.getvalue())
        self.assertIn("Type 0 to delete the pending AMI and snapshot.", self.err.getvalue())

    def test_unusable_build_requires_separate_discard_confirmation_and_a_fresh_plan(self):
        pending = {
            "workspace": BUILDER, "build_id": ATTEMPT, "phase": "candidate", "started_at": "today",
            "image_id": "ami-new", "snapshot_id": "snap-new", "discard_reason": "The source AMI changed.",
        }
        preview = plan(pending=pending)
        self.images.plan.return_value = preview
        with patch("sys.stdin", io.StringIO("0\n")), self.assertRaisesRegex(maintenance.MaintenanceError, "interactive terminal"):
            session.reconcile_images(CONTEXT, True, "self-ip")
        for response in ("1\n", "\n", "00\n", "", "no\n"):
            with (
                self.subTest(response=response),
                patch("sys.stdin", io.StringIO(response)) as stdin,
                patch.object(stdin, "isatty", return_value=True),
                self.assertRaisesRegex(maintenance.MaintenanceError, "cancelled"),
            ):
                session.reconcile_images(CONTEXT, True, "self-ip")
        self.images.recover.assert_not_called()
        self.play.assert_not_called()
        self.images.retire.assert_not_called()
        for value in (ATTEMPT, "ami-new", "snap-new"):
            self.assertIn(value, self.out.getvalue())
        self.assertIn("The source AMI changed.", self.err.getvalue())
        self.assertIn(f"Type 0 to discard only the resources for build {ATTEMPT}", self.err.getvalue())
        self.assertNotIn("Type 1", self.err.getvalue())
        self.images.plan.side_effect = [preview, plan("x86_64")]
        with (
            patch("sys.stdin", io.StringIO("0\nno\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
            self.assertRaisesRegex(maintenance.MaintenanceError, "cancelled"),
        ):
            session.reconcile_images(CONTEXT, False, "self-ip")
        self.images.recover.assert_called_once_with(ATTEMPT, discard=pending)
        self.assertIn("Build x86_64 from ami-a", self.out.getvalue())
        self.images.begin.assert_not_called()
        self.images.retire.assert_not_called()

    def test_operation_rejects_a_workspace_for_another_attempt(self):
        maintenance.record_operation(session.INFRA, CONTEXT, BUILDER, ATTEMPT)
        operation = maintenance.read_operation(session.INFRA)
        path = session.INFRA / ".amis/operation.json"
        for name in ("ami-x86-012345abcdef", "ami-builder-x86-012345abcdef"):
            with self.subTest(workspace=name):
                path.write_text(json.dumps({**operation, "workspace": name}))
                with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify interrupted maintenance"):
                    maintenance.read_operation(session.INFRA)

    def test_maintenance_lock_allows_status_and_prevents_overlapping_launches(self):
        with session.lock("maintenance"):
            maintenance.record_operation(session.INFRA, CONTEXT, BUILDER, ATTEMPT)
            with self.assertRaisesRegex(session.SessionError, ATTEMPT):
                session.run("up", ["-n", "test", "-t", "c7i.large"])
            session.run("status", [])
        record = self.play.call_args.kwargs["bench_known_sessions"][BUILDER]
        self.assertIn("PID", record["operation"])
        self.assertTrue(record["needs_recovery"])
        with self.assertRaisesRegex(session.SessionError, "interrupted"):
            session.run("up", ["-n", "test", "-t", "c7i.large"])

    def test_only_the_matching_new_instance_can_trigger_defect_teardown(self):
        folder = session.directory("bench")
        folder.mkdir(parents=True)
        marker = folder / "image-defect.json"
        defect = {"image_id": "ami-a", "instance_id": "i-new", "reason": "missing kernel settings", "profile": "test"}
        record = {"image": {"mode": "ami", "id": "ami-a"}, "instance_id": "i-new",
                  "account_id": CONTEXT["account"], "region": CONTEXT["region"]}
        self.play.side_effect = subprocess.CalledProcessError(2, "ansible")
        with patch.object(session, "session_record", return_value=record), patch.object(session, "down") as down:
            marker.write_text(json.dumps({**defect, "instance_id": "i-old"}))
            with self.assertRaisesRegex(session.SessionError, "does not match"):
                session.handle_image_defect("bench")
            marker.write_text(json.dumps(defect))
            with self.assertRaises(subprocess.CalledProcessError):
                session.run("up", ["-n", "bench"])
            self.images.defect.assert_not_called()
            down.assert_not_called()
            with patch.object(session, "check_selection", return_value=None), self.assertRaises(subprocess.CalledProcessError):
                session.run("up", ["-n", "bench", "-t", "c7i.large"])
            self.images.defect.assert_called_once_with("ami-a", defect["reason"])
            down.assert_called_once_with("bench", [])

    def test_interruption_preserves_the_session_and_reports_its_saved_deadline(self):
        self.play.side_effect = KeyboardInterrupt()
        record = {"instance_id": "i-running", "deadline_unix": 4102444800}
        with patch.object(session, "session_record", return_value=record), self.assertRaises(KeyboardInterrupt):
            session.run("up", ["-n", "bench"])
        self.assertEqual(self.play.call_count, 1)
        self.assertIn("2100-01-01T00:00:00", self.err.getvalue())
        self.assertIn("make up ARGS='--name bench'", self.err.getvalue())
        self.assertIn("make down ARGS='--name bench'", self.err.getvalue())
