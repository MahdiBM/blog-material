import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import ANY, call, patch

from infra.ansible import maintenance, session
from infra.ansible.playbooks.filter_plugins import terminal


CONTEXT = {"account": "123456789012", "region": "us-east-2", "profile": "test"}
ATTEMPT = "abc123def456"
BUILDER = f"ami-builder-x86-{ATTEMPT}"
ARM_ATTEMPT = "123456abcdef"
ARM_BUILDER = f"ami-builder-arm-{ARM_ATTEMPT}"
ATTEMPTS = {
    "x86_64": {"workspace": BUILDER, "build_id": ATTEMPT},
    "arm64": {"workspace": ARM_BUILDER, "build_id": ARM_ATTEMPT},
}
RATES = {
    "builders": {
        "x86_64": {"instance_type": "c7i.large", "hourly_price_usd": "0.08925"},
        "arm64": {"instance_type": "c7g.large", "hourly_price_usd": "0.0723"},
    },
    "gp3_monthly_usd_per_gib": "0.08", "ipv4_hourly_usd": "0.005", "snapshot": "0.05",
}


def plan(*build, active=None, delete=(), destroy=False, pending=None):
    return {
        "destroy": destroy, "build": list(build), "reasons": [], "snapshots": [], "retained_snapshot_bytes": {}, "pending": pending or {},
        "sources": {} if destroy else {"x86_64": "ami-a", "arm64": "ami-b"}, "root_volume_size_gib": 16,
        "delete": list(delete), "active": active or {}, "inputs": {},
    }


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        infra = Path(temp.name)
        self.enterContext(patch.object(tempfile, "tempdir", temp.name))
        self.enterContext(patch.multiple(
            session, INFRA=infra, TERRAFORM=infra / "terraform", WORKSPACES=infra / "terraform/terraform.tfstate.d",
            SESSIONS=infra / ".sessions", LOCKS=infra / ".sessions/.locks",
        ))
        self.enterContext(patch.dict(os.environ, TF_CLI_ARGS="", TF_CLI_ARGS_apply="", TF_CLI_ARGS_destroy=""))
        self.enterContext(patch.object(terminal, "PALETTE", {}))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))
        self.images = self.enterContext(patch.object(session, "Images", autospec=True)).return_value
        self.images.state.return_value = {"pending": {}}
        self.images.plan.return_value = plan()
        self.images.begin.side_effect = self.reserve
        self.images.retire.return_value = plan()
        self.images.recover.return_value = None
        self.rates = self.enterContext(patch.object(session, "read_playbook_result", return_value=RATES))
        self.enterContext(patch.object(session, "prepare"))
        self.enterContext(patch.object(session, "check_bootstrap"))
        self.play = self.enterContext(patch.object(session, "playbook"))

    def reserve(self, initial, attempts):
        return {arch: {"mode": "builder", "id": initial["sources"][arch], "build_id": attempt["build_id"]}
                for arch, attempt in attempts.items()}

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
        initial = plan("x86_64", "arm64")
        final = plan(active={"x86_64": "ami-x86_64", "arm64": "ami-arm64"})
        final["retained_snapshot_bytes"] = {"x86_64": 11 * 1024**3, "arm64": 10 * 1024**3}
        self.images.plan.side_effect = [initial, final]
        with patch.object(subprocess, "run"), patch.object(session, "build_images") as build:
            session.run("bootstrap", ["--", "-auto-approve"])
        build.assert_called_once_with(self.images, CONTEXT, initial, RATES["builders"], "self-ip")
        self.images.retire.assert_not_called()
        self.assertIn("~$1.0500/month for 21.00 GiB measured", self.out.getvalue())
        self.assertNotIn("$0 build cost", self.out.getvalue())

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
                self.assertEqual(initial.args[0], ["terraform", "init", "-no-color", "-input=false", "-lockfile=readonly"])
                self.assertEqual(destroy.args[0], ["terraform", "destroy", "-no-color"])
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
        self.assertEqual(self.out.getvalue().count("BENCHMARK AMIs"), 1)
        self.assertIn("$0 build cost", self.out.getvalue())
        self.assertIn("~$0.6500/month for 13.00 GiB measured", self.out.getvalue())
        self.assertNotIn("checkip", self.out.getvalue())

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": ""})
    def test_preview_distinguishes_replacements_prices_limits_and_open_ssh(self):
        current = plan("arm64", active={"x86_64": "ami-keep", "arm64": "ami-old"}, delete=["ami-old"])
        current["reasons"] = ["arm64 · The arm64 setup inputs changed (roles/benchmark_tools/tasks/install.yml)."]
        current["snapshots"] = ["snap-old"]
        ranges = "192.0.2.1/32,::/0"
        clock = self.enterContext(patch.object(maintenance, "datetime"))
        clock.now.return_value = session.datetime(2026, 12, 19, tzinfo=session.UTC)
        maintenance.preview(CONTEXT, current, RATES, ranges)
        palette = terminal.bench_palette(True, "dark")
        with patch.object(terminal, "PALETTE", palette), redirect_stdout(io.StringIO()) as colored:
            maintenance.preview(CONTEXT, current, RATES, ranges)
            output = colored.getvalue()
            self.assertTrue(output.startswith(terminal.bench_heading("BENCHMARK AMIs · 123456789012 · us-east-2")))
            self.assertIn(terminal.bench_color("arm64", "cyan") + " · The arm64 setup inputs changed", output)
        plain = self.out.getvalue()
        self.assertEqual(re.sub(r"\033\[[0-9;]+m", "", output), plain)
        lines = plain.splitlines()
        self.assertIn("  Will keep the x86_64 AMI (ami-keep).", lines)
        self.assertIn("  Will replace the arm64 AMI (ami-old).", lines)
        self.assertIn("  Will remove ami-old and the associated project snapshots once all builds succeed.", lines)
        self.assertIn("  Will build the arm64 AMI from ami-b on c7g.large · 16 GiB · $0.0790/h", lines)
        self.assertIn(f"  Builder SSH · Will allow connections from {ranges}", lines)
        self.assertIn("  Build cost · Estimated ~$0.0070 · Max ~$0.0791", lines)
        self.assertNotIn("Per builder ·", plain)
        self.assertNotIn("one-hour deadline", plain)
        self.assertNotIn("Retries, longer waits", plain)
        for role, text in (
            ("purple", "x86_64"), ("success", "Will keep"), ("warning", "Will replace"), ("error", "Will remove"),
            ("value", "ami-old"), ("value", "snap-old"), ("value", "c7g.large"), ("price", "$0.0790/h"),
            ("price", "~$0.0070"), ("limit", "~$0.0791"),
            ("price", "~$1.1000/month"), ("limit", "~$1.6000/month"),
            ("value", "192.0.2.1/32"), ("error", "::/0"), ("warning", "WARNING:"),
        ):
            self.assertIn(f"\033[1;{palette[role]}m{text}\033[0m", output)

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": ""})
    def test_builder_announcements_color_the_complete_quoted_commands(self):
        folder = session.INFRA / "with spaces"
        folder.mkdir()
        with patch.object(tempfile, "tempdir", str(folder)):
            logs = {arch: self.enterContext(session.BuilderLog(arch, threading.Event())) for arch in ATTEMPTS}
        with patch.object(terminal, "PALETTE", terminal.bench_palette(True, "light")):
            session.announce_builders(logs)
            session.announce_builders({"arm64": logs["arm64"]})
            output = self.out.getvalue()
            building = terminal.bench_color("Building", "progress")
            x86 = terminal.bench_color("x86_64", "purple")
            arm = terminal.bench_color("arm64", "cyan")
            self.assertIn(f"{building} {x86} and {arm} AMIs in parallel...", output)
            self.assertIn(f"{building} the {arm} AMI...", output)
            for log in logs.values():
                command = f"tail -F -n30 {shlex.quote(str(log.path))}"
                self.assertIn("  " + terminal.bench_color(command, "command"), output.splitlines())

    def test_confirmation_only_mentions_a_public_ip_lookup_when_planned(self):
        for current, ssh_ip, action in (
            (plan("arm64"), "self-ip", "approve the AMI changes and the public IPv4 lookup"),
            (plan("arm64"), "192.0.2.1/32", "approve the AMI changes"),
            (plan(delete=["ami-old"]), "self-ip", "remove the selected AMIs and their snapshots"),
        ):
            self.images.plan.return_value = current
            with (
                self.subTest(action=action),
                patch("sys.stdin", io.StringIO("no\n")) as stdin,
                patch.object(stdin, "isatty", return_value=True),
                self.assertRaisesRegex(maintenance.MaintenanceError, "cancelled"),
            ):
                session.reconcile_images(CONTEXT, False, ssh_ip)
            self.assertEqual(self.err.getvalue().splitlines()[-1], f"Press Enter to {action}. Press Ctrl+C to cancel.")

    def test_deletion_requires_consent_even_when_no_builder_runs(self):
        retiring = plan(destroy=True, active={"x86_64": "ami-old"}, delete=["ami-old"])
        self.images.plan.return_value = retiring
        with patch("sys.stdin", io.StringIO("")), self.assertRaisesRegex(maintenance.MaintenanceError, "terminal"):
            session.reconcile_images(CONTEXT, False, None, destroy=True)
        self.assertIn("  Will remove the x86_64 AMI (ami-old).", self.out.getvalue().splitlines())
        self.assertIn("  Will remove ami-old and the associated project snapshots.", self.out.getvalue().splitlines())
        self.assertIn("The AMIs and snapshots will be deleted before Terraform removes the shared resources.", self.out.getvalue())
        self.images.retire.assert_not_called()
        self.play.reset_mock()
        session.reconcile_images(CONTEXT, True, None, destroy=True)
        self.images.retire.assert_called_once_with(retiring)
        self.rates.assert_not_called()
        self.play.assert_called_once_with("check-bootstrap", [], bootstrap_action="unbootstrap")

    def simulate_builders(self, *, setup=None, capture=None, publish=None, cleanup=None):
        records = {}
        self.enterContext(patch.object(session, "session_record", side_effect=records.get))

        def play(target, arguments, name, **variables):
            arch = session.builder_workspace_arch(name)
            ready = session.directory(name) / "image-ready.json"
            if target == "up":
                image = variables["bench_build"]["image"]
                self.assertEqual(variables["bench_build"]["architecture"], arch)
                self.assertEqual(image["build_id"], maintenance.read_operations(session.INFRA)[name]["build_id"])
                records[name] = {"instance_id": f"i-{arch}", "image": image}
                ready.parent.mkdir(parents=True)
                ready.write_text(json.dumps({"instance_id": f"i-{arch}", "build_id": image["build_id"]}))
                if setup:
                    setup(arch, variables["log"])
            else:
                self.assertEqual(target, "down")
                if cleanup:
                    cleanup(arch)
                ready.unlink()
                ready.parent.rmdir()
                del records[name]

        def create(arch, approved, build_id, instance_id, *, cancel, progress):
            self.assertEqual(instance_id, f"i-{arch}")
            if capture:
                capture(arch, cancel)
            return {"image_id": f"ami-{arch}", "snapshot_id": f"snap-{arch}"}

        def verify(arch, approved, build_id, *, cancel, progress):
            self.assertNotIn(session.builder_name(arch, build_id), records)
            if publish:
                publish(arch)

        self.play.side_effect = play
        self.images.capture.side_effect = create
        self.images.publish.side_effect = verify

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": ""})
    def test_builder_launch_colors_the_action_and_instance_type(self):
        self.simulate_builders()
        with patch.object(terminal, "PALETTE", terminal.bench_palette(True, "dark")):
            session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
            launching = terminal.bench_color("Launching", "progress")
            for arch, color in (("x86_64", "purple"), ("arm64", "cyan")):
                label = terminal.bench_color(f"{arch:<6}", color)
                instance = terminal.bench_color(RATES["builders"][arch]["instance_type"], "value")
                self.assertIn(f"  {label}  {launching} {instance} and setting up Swift…", self.out.getvalue().splitlines())

    def test_setups_and_captures_overlap_and_retirement_waits_for_both_publications(self):
        initial = plan("x86_64", "arm64", active={"x86_64": "ami-old"}, delete=["ami-old"])
        retiring = plan(active={"x86_64": "ami-x86_64", "arm64": "ami-arm64"}, delete=["ami-old"])
        retiring["snapshots"] = ["snap-arm64", "snap-old", "snap-x86_64"]
        self.images.plan.side_effect = [initial, retiring]
        final = plan(active=retiring["active"])
        final["snapshots"] = ["snap-arm64", "snap-x86_64"]
        final["retained_snapshot_bytes"] = {"x86_64": 7 * 1024**3, "arm64": 6 * 1024**3}
        self.images.retire.return_value = final
        setup, capture = threading.Barrier(2, timeout=5), threading.Barrier(2, timeout=5)
        prefix = "Building x86_64 and arm64 AMIs in parallel...\nTo follow both builders, run these commands in separate terminals.\n"

        def launched(arch, log):
            self.assertIn(prefix, self.out.getvalue())
            self.assertEqual(len(maintenance.read_operations(session.INFRA)), 2)
            setup.wait()

        self.simulate_builders(setup=launched, capture=lambda arch, cancel: capture.wait(),
                               publish=lambda arch: self.images.retire.assert_not_called())
        folder = session.INFRA / "with spaces"
        folder.mkdir()
        with patch.object(tempfile, "tempdir", str(folder)), patch.object(maintenance, "datetime", wraps=session.datetime) as clock:
            clock.now.return_value = session.datetime(2026, 12, 19, tzinfo=session.UTC)
            session.reconcile_images(CONTEXT, True, "192.0.2.1/32")
        self.assertEqual(self.images.begin.call_count, 1)
        self.assertEqual({item.args[0] for item in self.images.publish.call_args_list}, set(ATTEMPTS))
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.images.retire.assert_called_once_with(retiring)
        output = self.out.getvalue()
        self.assertEqual(output.count(prefix), 1)
        lines = output.split(prefix)[1].splitlines()
        for line, arch in zip(lines[:2], ATTEMPTS, strict=True):
            *command, path = shlex.split(line)
            self.assertEqual(command, ["tail", "-F", "-n30"])
            self.assertEqual(Path(path).parent, folder)
            self.assertTrue(Path(path).name.startswith(f"ami-{arch}-"))
            self.assertIn(f"AMI ready · ami-{arch} · snapshot snap-{arch}", Path(path).read_text())
        self.assertIn("  Build cost · Estimated ~$0.0153 · Max ~$0.1750", output.splitlines())
        self.assertIn("~$1.1000/month for 22 GiB estimated", output)
        self.assertNotIn("checkip", output)
        self.rates.assert_called_once()
        summary = output.rsplit("AMI ready ·", 1)[1]
        self.assertIn("arm64 · ami-arm64 · ready", summary)
        self.assertIn("x86_64 · ami-x86_64 · ready", summary)
        self.assertIn("Current root snapshots · snap-arm64, snap-x86_64", summary)
        self.assertIn("~$0.6500/month for 13.00 GiB measured", summary)
        self.assertNotIn("$0 build cost", summary)

    def test_a_successful_builder_publishes_while_its_sibling_is_in_setup_and_survives_a_retry(self):
        for slow, fast in (("arm64", "x86_64"), ("x86_64", "arm64")):
            with self.subTest(slow=slow):
                published = threading.Event()

                def launch(arch, log):
                    if arch == slow:
                        self.assertTrue(published.wait(5))
                        raise subprocess.CalledProcessError(2, "builder setup")

                def publish(arch):
                    self.assertEqual(arch, fast)
                    published.set()

                self.simulate_builders(setup=launch, publish=publish)
                self.images.clear_uncaptured.return_value = True
                initial = plan("x86_64", "arm64", delete=["ami-old"])
                retry = plan(slow, active={fast: f"ami-{fast}"}, delete=["ami-old"])
                self.images.plan.side_effect = [initial, retry, plan(delete=["ami-old"])]
                self.images.retire.reset_mock()
                with self.assertRaises(subprocess.CalledProcessError):
                    session.reconcile_images(CONTEXT, True, "self-ip")
                self.assertTrue(published.is_set())
                self.images.retire.assert_not_called()
                self.assertFalse(maintenance.read_operations(session.INFRA))
                self.simulate_builders()
                session.reconcile_images(CONTEXT, True, "self-ip")
                self.assertEqual(list(self.images.begin.call_args.args[1]), [slow])
                self.assertEqual(self.images.publish.call_args.args[0], slow)
                self.images.retire.assert_called_once()
                self.assertIn(f"Building the {slow} AMI...\nTo follow the builder’s output, run this command in another terminal.",
                              self.out.getvalue())

    def test_simultaneous_capture_failures_preserve_each_unconfirmed_attempt(self):
        both = threading.Barrier(2, timeout=5)

        def capture(arch, cancel):
            both.wait()
            raise session.ImageError(f"{arch} timed out")

        self.simulate_builders(capture=capture)
        self.images.clear_uncaptured.return_value = False
        self.images.plan.return_value = plan("x86_64", "arm64")
        with self.assertRaisesRegex(session.ImageError, "timed out"):
            session.reconcile_images(CONTEXT, True, "self-ip")
        self.assertEqual(self.images.clear_uncaptured.call_count, 2)
        operations = maintenance.read_operations(session.INFRA)
        self.assertEqual(len(operations), 2)
        self.assertTrue(all(not operation["active"] for operation in operations.values()))
        for arch in ATTEMPTS:
            self.assertIn(f"{arch} timed out", self.out.getvalue())
        self.images.publish.assert_not_called()
        self.images.retire.assert_not_called()

    def test_both_workers_must_start_before_any_ami_is_reserved(self):
        submit = session.ThreadPoolExecutor.submit
        calls = 0

        def start_one(pool, worker, arch):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("cannot start second worker")
            return submit(pool, worker, arch)

        with patch.object(session.ThreadPoolExecutor, "submit", start_one), self.assertRaisesRegex(RuntimeError, "second worker"):
            session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
        self.images.begin.assert_not_called()
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.play.assert_not_called()

    def test_interruption_before_launch_rolls_back_both_reservations(self):
        with patch.object(session, "announce_builders", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
        self.images.cancel_reservations.assert_called_once_with(self.images.begin.call_args.args[1])
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.play.assert_not_called()

    def test_reservation_is_rolled_back_if_recording_the_operations_fails(self):
        with (
            patch.object(maintenance, "record_operations", side_effect=maintenance.MaintenanceError("record failed")),
            self.assertRaisesRegex(maintenance.MaintenanceError, "record failed"),
        ):
            session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
        self.images.cancel_reservations.assert_called_once_with(self.images.begin.call_args.args[1])
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.play.assert_not_called()

    def test_interrupt_wakes_both_captures_and_protects_cleanup(self):
        both = threading.Barrier(2, timeout=5)
        previous = signal.getsignal(signal.SIGINT)

        def capture(arch, cancel):
            both.wait()
            if arch == "arm64":
                os.kill(os.getpid(), signal.SIGINT)
            self.assertTrue(cancel.wait(5))
            raise KeyboardInterrupt

        self.simulate_builders(capture=capture)
        self.images.clear_uncaptured.return_value = False
        with self.assertRaises(KeyboardInterrupt):
            session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
        self.assertIs(signal.getsignal(signal.SIGINT), previous)
        self.assertEqual(self.images.clear_uncaptured.call_count, 2)
        self.images.publish.assert_not_called()
        self.assertIn("unresolved", self.err.getvalue())

    def test_interruption_during_cleanup_finishes_teardown_and_preserves_both_candidates(self):
        logs, cleaned = {}, set()
        both = threading.Barrier(2, timeout=5)

        def cleanup(arch):
            both.wait()
            if arch == "arm64":
                os.kill(os.getpid(), signal.SIGINT)
            self.assertTrue(logs[arch].cancel.wait(5))
            cleaned.add(arch)

        self.simulate_builders(setup=lambda arch, log: logs.update({arch: log}), cleanup=cleanup)
        with self.assertRaises(KeyboardInterrupt):
            session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
        self.assertEqual(cleaned, set(ATTEMPTS))
        self.assertEqual(len(maintenance.read_operations(session.INFRA)), 2)
        self.images.publish.assert_not_called()
        self.images.clear_uncaptured.assert_not_called()

    def test_an_unverified_setup_process_blocks_cleanup_and_remains_active(self):
        def fail(target, args, name, **variables):
            variables["log"].safe_to_clean = False
            raise OSError("unverified child")

        self.play.side_effect = fail
        with self.assertRaisesRegex(OSError, "unverified child"):
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.assertEqual(self.play.call_count, 1)
        [operation] = maintenance.read_operations(session.INFRA).values()
        self.assertTrue(operation["active"])
        self.assertIn("billing may continue", self.out.getvalue())
        self.images.clear_uncaptured.assert_not_called()

    def test_one_rebuild_includes_stopped_disk_time_and_the_retained_snapshot(self):
        current = plan("arm64", active={"x86_64": "ami-keep"})
        current["retained_snapshot_bytes"] = {"x86_64": 11875123200}
        rates = {**RATES, "snapshot": "0.06", "gp3_monthly_usd_per_gib": "0.12"}
        with patch.object(maintenance, "datetime") as clock:
            clock.now.return_value = session.datetime(2026, 12, 19, tzinfo=session.UTC)
            maintenance.preview(CONTEXT, current, rates, "self-ip")
        self.assertIn("  Build cost · Estimated ~$0.0072 · Max ~$0.0799", self.out.getvalue().splitlines())
        self.assertIn("~$1.3236/month for 11.06 GiB measured + 11 GiB estimated", self.out.getvalue())

    def builder_record(self, name=BUILDER):
        arch = session.builder_workspace_arch(name)
        return {"instance_id": "i-build", "image": {"mode": "builder", "id": plan()["sources"][arch], "build_id": ATTEMPT}}

    def ready_builder(self, name):
        record = self.builder_record(name)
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
            session.build_images(self.images, CONTEXT, initial, RATES["builders"], "self-ip")
        self.images.publish.assert_called_once_with("x86_64", initial, ATTEMPT, cancel=ANY, progress=ANY)
        self.images.clear_uncaptured.assert_not_called()
        self.assertFalse(maintenance.read_operations(session.INFRA))
        output = self.out.getvalue()
        self.assertLess(output.index("waiting for AWS"), output.index("Cleaning up temporary builder"))
        self.assertLess(output.index("Cleaning up temporary builder"), output.index("AMI ready · ami-new · snapshot snap-new"))

    def test_builder_children_cannot_start_before_their_group_is_recorded(self):
        program = """
import json, os, sys
from pathlib import Path

operation = json.loads(Path(sys.argv[1]).read_text())
attempt = operation["attempts"][sys.argv[2]]
assert attempt["active"] and attempt["process_group"] == os.getpgrp()
assert sys.stdin.read() == ""
"""
        self.simulate_builders()
        play = self.play.side_effect

        def run(target, arguments, name, **variables):
            arch = session.builder_workspace_arch(name)
            path = session.INFRA / ".amis/operation.json"
            variables["log"].run([sys.executable, "-B", "-c", program, str(path), arch],
                                 env=os.environ, step=target, setup=target == "up")
            play(target, arguments, name, **variables)

        self.play.side_effect = run
        session.build_images(self.images, CONTEXT, plan(*ATTEMPTS), RATES["builders"], "self-ip")
        self.assertEqual(self.play.call_count, 4)
        self.assertFalse(maintenance.read_operations(session.INFRA))

    def test_cleanup_rechecks_the_workspace_after_capture_before_teardown_or_publication(self):
        record = self.ready_builder(BUILDER)
        for changed in ({"instance_id": "i-other"}, {"account_id": "000000000000"}, {"region": "us-west-1"},
                        {"image": {"mode": "ami"}}, {"image": {**record["image"], "build_id": ARM_ATTEMPT}},
                        {"image": {**record["image"], "id": "ami-other"}}):
            with (
                self.subTest(changed=changed),
                patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
                patch.object(session, "session_record", side_effect=[None, record, {**record, **changed}]),
                self.assertRaisesRegex(session.SessionError, "does not match"),
            ):
                session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
            self.assertEqual([item.args[0] for item in self.play.call_args_list], ["up"])
            self.images.publish.assert_not_called()
            self.images.clear_uncaptured.assert_not_called()
            self.assertFalse(maintenance.read_operations(session.INFRA)[BUILDER]["active"])
            maintenance.finish_operation(session.INFRA, ATTEMPT)
            self.play.reset_mock()

    def test_failed_setup_never_tears_down_an_unrelated_session(self):
        self.play.side_effect = subprocess.CalledProcessError(2, "ansible-playbook up")
        unrelated = {"instance_id": "i-other", "image": {"mode": "ami", "id": "ami-other"}}
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, unrelated]),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.assertEqual(self.play.call_count, 1)
        self.assertIn("does not match", self.out.getvalue())
        self.images.clear_uncaptured.assert_not_called()
        self.images.publish.assert_not_called()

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
                    session.build_images(self.images, CONTEXT, initial, RATES["builders"], "self-ip")
                self.images.begin.assert_called_once_with(initial, {arch: {"workspace": name, "build_id": ATTEMPT}})
                launch, cleanup = self.play.call_args_list
                self.assertEqual(launch.args, ("up", [], name))
                self.assertTrue(launch.kwargs["bench_builder"])
                self.assertEqual(launch.kwargs["bench_options"]["session_name"], name)
                self.assertEqual(launch.kwargs["bench_options"]["hours"], "1")
                self.assertEqual(launch.kwargs["bench_options"]["market"], "on-demand")
                self.assertEqual(cleanup, call("down", [], name, log=ANY, bench_preflight_only=False))
                operation = maintenance.read_operations(session.INFRA)[name]
                self.assertEqual(operation["workspace"], name)
                self.assertEqual(operation["build_id"], ATTEMPT)
                maintenance.finish_operation(session.INFRA, ATTEMPT)
        self.images.publish.assert_not_called()
        self.assertNotIn("AMI ready", self.out.getvalue())
        self.assertIn("Builder cleanup leaves any AMI and snapshot in place.", self.out.getvalue())

    def test_setup_failure_clears_records_after_verified_builder_cleanup(self):
        record = self.builder_record()
        setup_failure = subprocess.CalledProcessError(2, "ansible-playbook up")
        self.play.side_effect = [setup_failure, None]

        def clear_uncaptured(build_id, *, workspace):
            self.assertEqual(workspace, BUILDER)
            self.assertEqual(build_id, ATTEMPT)
            self.assertEqual(maintenance.read_operations(session.INFRA)[BUILDER]["build_id"], build_id)
            self.assertEqual(self.play.call_args, call("down", [], BUILDER, log=ANY, bench_preflight_only=False))
            return True

        self.images.clear_uncaptured.side_effect = clear_uncaptured
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, record, None]),
            self.assertRaises(subprocess.CalledProcessError) as raised,
        ):
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.assertIs(raised.exception, setup_failure)
        self.assertFalse(maintenance.read_operations(session.INFRA))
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
            self.assertRaises(subprocess.CalledProcessError) as raised,
        ):
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.assertEqual(raised.exception.cmd, "ansible-playbook up")
        self.assertIn("Cleanup of builder", self.out.getvalue())
        self.assertFalse(maintenance.read_operations(session.INFRA)[BUILDER]["active"])
        self.assertEqual(maintenance.read_operations(session.INFRA)[BUILDER]["build_id"], ATTEMPT)
        self.images.clear_uncaptured.assert_not_called()
        self.images.capture.assert_not_called()
        self.images.publish.assert_not_called()

    def test_failed_aws_check_preserves_the_operation_and_the_original_error(self):
        setup_failure = subprocess.CalledProcessError(2, "ansible-playbook up")
        self.play.side_effect = setup_failure
        self.images.clear_uncaptured.side_effect = session.ImageError("Cannot list snapshots")
        with patch.object(session.secrets, "token_hex", return_value=ATTEMPT), self.assertRaises(subprocess.CalledProcessError) as raised:
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.assertIs(raised.exception, setup_failure)
        self.assertEqual(maintenance.read_operations(session.INFRA)[BUILDER]["build_id"], ATTEMPT)
        self.assertIn("Cannot list snapshots", self.out.getvalue())
        self.assertIn("make bootstrap", self.out.getvalue())

    def test_preflight_failure_does_not_leave_a_build_operation(self):
        self.images.begin.side_effect = session.ImageError("AMI state changed after preflight")
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            self.assertRaisesRegex(session.ImageError, "AMI state changed after preflight"),
        ):
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.play.assert_not_called()

    def test_successful_playbook_without_cleanup_confirmation_never_captures(self):
        record = self.builder_record()
        with (
            patch.object(session.secrets, "token_hex", return_value=ATTEMPT),
            patch.object(session, "session_record", side_effect=[None, record, record, None]),
            self.assertRaisesRegex(session.SessionError, "Cleanup was not confirmed"),
        ):
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.images.capture.assert_not_called()
        self.images.publish.assert_not_called()
        self.assertEqual(self.play.call_args, call("down", [], BUILDER, log=ANY, bench_preflight_only=False))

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
            session.build_images(self.images, CONTEXT, plan("x86_64"), RATES["builders"], "self-ip")
        self.play.assert_not_called()
        self.assertTrue(state.is_file())
        self.assertEqual(backup.read_text(), "previous state")

    def test_new_builder_releases_its_empty_workspace_only_after_verified_teardown(self):
        state, backup = self.builder_workspace()
        maintenance.record_operations(session.INFRA, {**CONTEXT, "temporary_workspace": True}, {"x86_64": ATTEMPTS["x86_64"]})

        def delete_workspace(command, *, cwd, env, check):
            self.play.assert_called_once_with("down", [], BUILDER, log=None, bench_preflight_only=False)
            self.assertEqual(command, ["terraform", "workspace", "delete", "-no-color", BUILDER])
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
        self.assertEqual(maintenance.read_operations(session.INFRA)[BUILDER]["build_id"], ATTEMPT)

    def test_workspace_removal_is_scoped_to_verified_new_builders(self):
        state, backup = self.builder_workspace()
        with patch.object(session.subprocess, "run") as command:
            maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
            session.down_builder(BUILDER)
            maintenance.finish_operation(session.INFRA, ATTEMPT)
            maintenance.record_operations(session.INFRA, {**CONTEXT, "temporary_workspace": True}, {"x86_64": ATTEMPTS["x86_64"]})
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
            maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
            self.assertTrue(session.overview_records()[BUILDER]["busy"])
        for name in ("ami-builder-arm-012345abcdef", "ami-arm-012345abcdef"):
            with self.subTest(name=name), session.lock(f"session-{name}"):
                self.assertEqual({path.name for path in session.LOCKS.iterdir()}, {"builder-x86_64", "builder-arm64"})

    def test_named_teardown_finishes_only_a_verified_uncaptured_build(self):
        for cleared in (False, True):
            with self.subTest(cleared=cleared):
                if not maintenance.read_operations(session.INFRA):
                    maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
                record = self.builder_record()
                self.images.clear_uncaptured.return_value = cleared
                self.images.clear_uncaptured.reset_mock()
                with (
                    patch.object(os, "kill", side_effect=ProcessLookupError),
                    patch.object(session, "session_record", side_effect=[record, None]),
                ):
                    session.run("down", ["--name", BUILDER])
                self.assertEqual(self.play.call_args, call("down", [], BUILDER, log=ANY, bench_preflight_only=False))
                self.images.clear_uncaptured.assert_called_once_with(ATTEMPT, workspace=BUILDER)
                self.assertEqual(not maintenance.read_operations(session.INFRA), cleared)
        self.images.recover.assert_not_called()
        self.images.retire.assert_not_called()

    def test_named_teardown_rejects_active_or_mismatched_builds_and_preserves_failed_cleanup(self):
        maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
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
        self.assertEqual(maintenance.read_operations(session.INFRA)[BUILDER]["build_id"], ATTEMPT)

    def test_named_teardown_removes_only_the_inactive_builder_while_its_sibling_is_busy(self):
        maintenance.record_operations(session.INFRA, CONTEXT, ATTEMPTS)
        maintenance.deactivate_operation(session.INFRA, ATTEMPT)
        self.images.clear_uncaptured.return_value = True
        with session.lock(f"session-{ARM_BUILDER}"):
            records = session.overview_records()
            self.assertNotIn("busy", records[BUILDER])
            self.assertIn("inactive", records[BUILDER]["operation"])
            self.assertTrue(records[ARM_BUILDER]["busy"])
            with self.assertRaisesRegex(session.SessionError, "busy"):
                session.run("down", ["--name", ARM_BUILDER])
            with patch.object(session, "session_record", side_effect=[self.builder_record(), None]):
                session.run("down", ["--name", BUILDER])
        self.images.clear_uncaptured.assert_called_once_with(ATTEMPT, workspace=BUILDER)
        self.assertEqual(list(maintenance.read_operations(session.INFRA)), [ARM_BUILDER])

    def test_named_teardown_rejects_an_instance_that_disagrees_with_the_pending_ami(self):
        maintenance.record_operations(session.INFRA, CONTEXT, ATTEMPTS)
        maintenance.deactivate_operation(session.INFRA, ATTEMPT)
        pending = {**ATTEMPTS["x86_64"], "instance_id": "i-different"}
        self.images.state.return_value = {"pending": {"x86_64": pending}}
        with (
            patch.object(session, "session_record", return_value=self.builder_record()),
            self.assertRaisesRegex(session.SessionError, "does not match"),
        ):
            session.run("down", ["--name", BUILDER])
        self.play.assert_not_called()
        self.assertEqual(len(maintenance.read_operations(session.INFRA)), 2)

    def test_recovery_cleans_both_builders_before_waiting_on_either_capture(self):
        maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
        maintenance.deactivate_operation(session.INFRA, ATTEMPT)
        pending = {arch: {**attempt, "phase": "creating", "started_at": "today"} for arch, attempt in ATTEMPTS.items()}
        for attempt in pending.values():
            session.directory(attempt["workspace"]).mkdir(parents=True)
        initial = plan(pending=pending)
        self.images.plan.side_effect = [initial, plan(pending={"arm64": pending["arm64"]}), plan()]
        with (
            patch.object(session, "down_builder") as cleanup,
            patch("sys.stdin", io.StringIO("1\n1\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
        ):
            def recover(build_id, *, discard):
                self.assertEqual(cleanup.call_args_list, [call(BUILDER), call(ARM_BUILDER)])
                self.assertIsNone(discard)

            self.images.recover.side_effect = recover
            session.reconcile_images(CONTEXT, True, "self-ip")
        self.assertEqual(self.images.recover.call_args_list, [call(ATTEMPT, discard=None), call(ARM_ATTEMPT, discard=None)])
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.assertEqual(self.err.getvalue().count("Type 1 to verify"), 2)
        self.assertEqual(self.images.plan.call_count, 3)

    def test_a_timed_out_recovery_leaves_the_other_candidate_eligible_for_verification(self):
        maintenance.record_operations(session.INFRA, CONTEXT, ATTEMPTS)
        for attempt in ATTEMPTS.values():
            maintenance.deactivate_operation(session.INFRA, attempt["build_id"])
        pending = {arch: {**attempt, "phase": "creating"} for arch, attempt in ATTEMPTS.items()}
        initial = plan(pending=pending)
        self.images.plan.side_effect = [initial, initial, plan(pending={"x86_64": pending["x86_64"]})]
        self.images.recover.side_effect = [session.ImageError("timed out"), None]
        with (
            patch("sys.stdin", io.StringIO("1\n1\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
            self.assertRaisesRegex(session.SessionError, "x86_64 · timed out"),
        ):
            session.reconcile_images(CONTEXT, True, "self-ip")
        self.assertEqual(self.images.recover.call_args_list, [call(ATTEMPT, discard=None), call(ARM_ATTEMPT, discard=None)])
        self.assertEqual(list(maintenance.read_operations(session.INFRA)), [BUILDER])
        self.images.retire.assert_not_called()

    def test_unbootstrap_stops_before_shared_teardown_if_either_capture_remains_unresolved(self):
        pending = {arch: {**attempt, "phase": "creating", "started_at": "today"} for arch, attempt in ATTEMPTS.items()}
        self.rates.return_value = CONTEXT
        remaining = plan(destroy=True, pending={"arm64": pending["arm64"]})
        self.images.plan.side_effect = [plan(destroy=True, pending=pending), remaining, remaining]
        with (
            patch.object(subprocess, "run") as command,
            patch("sys.stdin", io.StringIO("0\n0\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
            self.assertRaisesRegex(session.SessionError, "unresolved"),
        ):
            session.run("unbootstrap", ["--", "-auto-approve"])
        self.assertEqual(self.images.recover.call_args_list, [call(item["build_id"], discard=item) for item in pending.values()])
        self.assertEqual(self.err.getvalue().count("Type 0 to delete"), 2)
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.args[0][1], "init")
        self.play.assert_not_called()
        self.images.retire.assert_not_called()

    def test_recovery_refuses_conflicting_ownership_before_cleaning_either_builder(self):
        maintenance.record_operations(session.INFRA, CONTEXT, ATTEMPTS)
        for attempt in ATTEMPTS.values():
            maintenance.deactivate_operation(session.INFRA, attempt["build_id"])
        pending = {"arm64": {"build_id": "d" * 12, "workspace": "ami-builder-arm-" + "d" * 12, "phase": "planned"}}
        self.images.plan.return_value = plan(pending=pending)
        with self.assertRaisesRegex(session.SessionError, "different builders"):
            session.reconcile_images(CONTEXT, True, "self-ip")
        self.play.assert_not_called()
        self.images.recover.assert_not_called()
        self.assertEqual(len(maintenance.read_operations(session.INFRA)), 2)

    def test_operation_without_pending_image_still_requires_confirmation_before_removal(self):
        maintenance.record_operations(session.INFRA, CONTEXT, ATTEMPTS)
        for attempt in ATTEMPTS.values():
            maintenance.deactivate_operation(session.INFRA, attempt["build_id"])
        arm = {**ATTEMPTS["arm64"], "phase": "candidate"}
        self.images.plan.side_effect = [plan(pending={"arm64": arm}), plan(pending={"arm64": arm}), plan()]
        with patch("sys.stdin", io.StringIO("1\n1\n")) as stdin, patch.object(stdin, "isatty", return_value=True):
            session.reconcile_images(CONTEXT, True, "self-ip")
        self.images.recover.assert_called_once_with(ARM_ATTEMPT, discard=None)
        self.assertIn("Type 1 to clear", self.err.getvalue())
        self.assertIn("Type 1 to verify", self.err.getvalue())
        self.assertFalse(maintenance.read_operations(session.INFRA))

    def test_recovery_refuses_a_different_instance_even_when_the_workspace_matches(self):
        pending = {"workspace": BUILDER, "build_id": ATTEMPT, "instance_id": "i-other", "phase": "creating"}
        with (
            patch.object(session, "session_record", return_value=self.builder_record()),
            self.assertRaisesRegex(session.SessionError, "does not match"),
        ):
            session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}))
        self.play.assert_not_called()
        self.images.recover.assert_not_called()

    def test_recovery_requires_stopped_owner_and_explicit_choice_even_with_auto_approve(self):
        name = f"ami-x86-{ATTEMPT}"
        session.directory(name).mkdir(parents=True)
        cleanup = self.enterContext(patch.object(session, "down_builder"))
        maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": {"workspace": name, "build_id": ATTEMPT}})
        pending = {"phase": "candidate", "build_id": ATTEMPT, "workspace": name, "started_at": "today"}
        self.images.plan.return_value = plan(pending={"x86_64": pending})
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
        self.images.plan.return_value = plan()
        self.assertEqual(maintenance.read_operations(session.INFRA)[name]["build_id"], ATTEMPT)
        self.images.recover.assert_not_called()
        with (
            patch.object(os, "kill", side_effect=ProcessLookupError),
            patch("sys.stdin", io.StringIO("1\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
        ):
            session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}))
        cleanup.assert_called_once_with(name)
        self.images.recover.assert_called_once_with(ATTEMPT, discard=None)
        self.assertFalse(maintenance.read_operations(session.INFRA))
        self.assertIn("Type 1 to verify the pending AMI", self.err.getvalue())
        self.assertIn("Any other input cancels.", self.err.getvalue())
        self.assertNotIn("delete", self.err.getvalue())
        self.assertIn(ATTEMPT, self.out.getvalue())
        self.assertNotIn(f"Type {ATTEMPT}", self.err.getvalue())

    def test_recovery_distinguishes_a_build_record_from_a_remaining_builder(self):
        pending = {"phase": "planned", "build_id": ATTEMPT, "workspace": BUILDER, "started_at": "today"}
        with patch("sys.stdin", io.StringIO("")), self.assertRaisesRegex(maintenance.MaintenanceError, "interactive terminal"):
            session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}))
        self.images.recover.assert_not_called()
        with patch("sys.stdin", io.StringIO("1\n")) as stdin, patch.object(stdin, "isatty", return_value=True):
            session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}))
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
                session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}))
        self.images.recover.assert_not_called()
        self.assertNotIn("Type 0", self.err.getvalue())
        with patch("sys.stdin", io.StringIO("1\n")) as stdin, patch.object(stdin, "isatty", return_value=True):
            session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}))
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
                        session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}), destroy=destroy)
                    self.images.recover.assert_not_called()
                    session.recover_images(self.images, CONTEXT, plan(pending={"x86_64": pending}), destroy=destroy)
                self.images.recover.assert_called_once_with(ATTEMPT, discard=pending)
        self.assertNotIn("Type 1", self.err.getvalue())
        self.assertIn("Type 0 to delete the pending AMI and snapshot.", self.err.getvalue())

    def test_unusable_build_requires_separate_discard_confirmation_and_a_fresh_plan(self):
        pending = {
            "workspace": BUILDER, "build_id": ATTEMPT, "phase": "candidate", "started_at": "today",
            "image_id": "ami-new", "snapshot_id": "snap-new", "discard_reason": "The source AMI changed.",
        }
        preview = plan(pending={"x86_64": pending})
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
        self.assertIn("Recovery will leave published AMIs and their snapshots untouched.", self.err.getvalue())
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
        self.assertIn("Will build the x86_64 AMI from ami-a", self.out.getvalue())
        self.images.begin.assert_not_called()
        self.images.retire.assert_not_called()

    def test_operation_rejects_a_workspace_for_another_attempt(self):
        maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
        operation = maintenance.read_operations(session.INFRA)[BUILDER]
        path = session.INFRA / ".amis/operation.json"
        for name in ("ami-x86-012345abcdef", "ami-builder-x86-012345abcdef"):
            with self.subTest(workspace=name):
                path.write_text(json.dumps({**operation, "workspace": name}))
                with self.assertRaisesRegex(maintenance.MaintenanceError, "Cannot verify interrupted maintenance"):
                    maintenance.read_operations(session.INFRA)

    def test_maintenance_lock_allows_status_and_prevents_overlapping_launches(self):
        with session.lock("maintenance"):
            maintenance.record_operations(session.INFRA, CONTEXT, {"x86_64": ATTEMPTS["x86_64"]})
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
