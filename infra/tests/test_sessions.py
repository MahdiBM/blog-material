import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from infra.ansible import session


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        infra = Path(temp.name) / "infra"
        terraform = infra / "terraform"
        bootstrap = terraform / "bootstrap"
        bootstrap.mkdir(parents=True)
        policy_id_file = Path(__file__).resolve().parents[1] / "terraform" / "bootstrap" / "policy-id.txt"
        policy_id = policy_id_file.read_text()
        (bootstrap / "policy-id.txt").write_text(policy_id)
        self.bootstrap_state = bootstrap / "terraform.tfstate"
        self.record_bootstrap({"Id": policy_id.strip()})
        self.enterContext(patch.multiple(
            session, INFRA=infra, TERRAFORM=terraform, WORKSPACES=terraform / "terraform.tfstate.d",
            SESSIONS=infra / ".sessions", LOCKS=infra / ".sessions" / ".locks",
        ))
        self.enterContext(patch.dict(os.environ, TF_WORKSPACE="another-shell", NO_COLOR="1"))
        self.commands = self.enterContext(patch.object(subprocess, "run", autospec=True))
        self.enterContext(redirect_stdout(io.StringIO()))

    def record_bootstrap(self, policy):
        self.bootstrap_state.write_text(json.dumps({
            "version": 4,
            "resources": [{
                "mode": "managed", "type": "aws_sns_topic_policy", "name": "alerts",
                "instances": [{"attributes": {"policy": json.dumps(policy)}}],
            }],
        }))

    def record(self, name, **values):
        state = session.state_file(name)
        state.parent.mkdir(parents=True, exist_ok=True)
        outputs = {"instance_id": f"i-{name}", **values}
        if name != "default":
            outputs.setdefault("session_name", name)
        state.write_text(json.dumps({
            "version": 4,
            "outputs": {key: {"value": value} for key, value in outputs.items()},
            "resources": [{"mode": "managed", "instances": [{}]}],
        }))

    def test_session_record_preserves_partial_prices_and_accepts_older_sessions(self):
        prices = {"disk_hourly_usd": "0.002150537634408602150537634409", "ipv4_hourly_usd": None}
        self.record("arm", additional_prices=prices)
        self.record("default")
        self.assertEqual(session.session_record("arm")["additional_prices"], prices)
        self.assertNotIn("additional_prices", session.session_record("default"))

    def test_existing_sessions_use_the_recorded_root_disk_even_without_a_size_output(self):
        self.record("default")
        state = session.state_file("default")
        data = json.loads(state.read_text())
        data["resources"] = [{
            "mode": "managed", "type": "aws_instance", "name": "bench",
            "instances": [
                {"attributes": {"id": "i-default", "root_block_device": [{"volume_size": 30}]}},
                {"attributes": {"id": "i-other", "root_block_device": [{"volume_size": 32}]}},
            ],
        }]
        state.write_text(json.dumps(data))
        self.assertEqual(session.overview_records()["default"]["root_volume_size_gib"], 30)
        session.run("status", ["-n", "default"])
        self.assertEqual(json.loads(self.commands.call_args.args[0][-1])["bench_recorded_volume_size_gib"], 30)
        self.record("arm", root_volume_size_gib=32)
        self.assertEqual(session.session_record("arm")["root_volume_size_gib"], 32)

    def test_new_launch_selects_only_its_workspace_and_separates_native_flags(self):
        self.record("default")
        self.record("instance-c9g")
        session.run("up", ["-n", "instance-c9gd", "-t", "c9gd.medium", "--", "-t", "setup", "-vvv"])
        command = self.commands.call_args
        self.assertEqual(command.kwargs["env"]["TF_WORKSPACE"], "instance-c9gd")
        self.assertEqual(command.kwargs["env"]["BENCH_SESSION_NAME"], "instance-c9gd")
        argv = command.args[0]
        options = json.loads(argv[-1])["bench_options"]
        self.assertEqual(options, {"session_name": "instance-c9gd", "type": "c9gd.medium"})
        self.assertEqual(argv[argv.index("playbooks/up.yml") + 1:-2], ["-t", "setup", "-vvv"])
        self.assertFalse((session.TERRAFORM / ".terraform" / "environment").exists())

    def test_existing_session_resumes_only_without_type(self):
        self.record("arm")
        session.run("up", ["-n", "arm", "--ssh-ip=self-ip"])
        argv = self.commands.call_args.args[0]
        self.assertEqual(json.loads(argv[-1])["bench_options"], {"session_name": "arm", "ssh_ip": "self-ip"})
        self.commands.reset_mock()
        with self.assertRaises(session.SessionError) as error:
            session.run("up", ["-n", "arm", "--type=c9gd.medium", "-s", "self-ip", "-H", "1", "--", "-vv"])
        self.assertIn("already exists", str(error.exception))
        self.assertIn("omit `--type`", str(error.exception))
        self.assertIn("make up ARGS='-n arm -s self-ip -- -vv'", str(error.exception))
        self.assertIn("make status", str(error.exception))
        self.commands.assert_not_called()

    def test_up_and_extend_require_the_current_bootstrap(self):
        self.record("arm")
        commands = (
            ("up", ["-n", "new", "-t", "c9gd.medium"]),
            ("up", ["-n", "arm"]),
            ("extend", ["-n", "arm", "-H", "1"]),
        )
        for state in ("missing", "outdated", "no policy ID", "malformed"):
            if state == "missing":
                self.bootstrap_state.unlink()
            elif state == "malformed":
                self.bootstrap_state.write_text("{")
            else:
                self.record_bootstrap({"Id": "mahdibm-materials-bootstrap-v1"} if state == "outdated" else {})
            for target, args in commands:
                with self.subTest(state=state, target=target, args=args):
                    with self.assertRaises(session.SessionError) as error:
                        session.run(target, args)
                    if state != "malformed":
                        self.assertIn("make bootstrap", str(error.exception))
                    self.commands.assert_not_called()

    def test_existing_sessions_remain_accessible_with_outdated_bootstrap(self):
        self.record_bootstrap({"Id": "mahdibm-materials-bootstrap-v1"})
        self.record("arm")
        folder = session.directory("arm")
        folder.mkdir(parents=True)
        (folder / "ssh_config").touch()
        self.commands.return_value.returncode = 0
        for target, args in (
            ("status", []),
            ("status", ["-n", "arm"]),
            ("sync", ["-n", "arm"]),
            ("ssh", ["-n", "arm"]),
        ):
            self.commands.reset_mock()
            with self.subTest(target=target, args=args), redirect_stderr(io.StringIO()) as stderr:
                session.run(target, args)
                self.commands.assert_called()
                self.assertEqual(stderr.getvalue().count("make bootstrap"), 1, stderr.getvalue())
        with redirect_stderr(io.StringIO()) as stderr, patch.object(session, "playbook", side_effect=self.simulate_teardown):
            session.run("down", ["-n", "arm"])
        self.assertEqual(stderr.getvalue().count("make bootstrap"), 1, stderr.getvalue())
        self.assertIsNone(session.session_record("arm"))

    def test_skipped_cleanup_cannot_report_success(self):
        self.record("arm")
        for selector in (["-n", "arm"], ["--all-sessions"]):
            with self.subTest(selector=selector), self.assertRaisesRegex(session.SessionError, "arm"):
                session.run("down", [*selector, "--", "--limit", "bench"])
            self.assertEqual(session.session_names(), ["arm"])

    def test_cleanup_preview_never_reports_removal(self):
        self.record("arm")
        for selector in (["-n", "arm"], ["--all-sessions"]):
            with self.subTest(selector=selector), redirect_stdout(io.StringIO()) as stdout:
                session.run("down", [*selector, "--", "--list-tasks"])
                self.assertNotIn("Removed", stdout.getvalue())
                self.assertEqual(session.session_names(), ["arm"])

    def test_snapshot_workspace_is_private_and_removed_on_failure(self):
        self.record("arm")
        for target in ("up", "sync"):
            with self.subTest(target=target), patch.object(session, "playbook", side_effect=subprocess.CalledProcessError(2, target)) as command:
                with self.assertRaises(subprocess.CalledProcessError):
                    session.run(target, ["-n", "arm"])
                self.assertFalse(Path(command.call_args.kwargs["bench_sync_workspace"]).exists())

    def test_bulk_cleanup_warns_once_with_outdated_bootstrap(self):
        self.record_bootstrap({"Id": "mahdibm-materials-bootstrap-v1"})
        for name in ("arm", "zen"):
            self.record(name)
        with redirect_stderr(io.StringIO()) as stderr, patch.object(session, "playbook", side_effect=self.simulate_teardown):
            session.run("down", ["--all-sessions"])
        self.assertEqual(session.session_names(), [])
        self.assertEqual(stderr.getvalue().count("make bootstrap"), 1, stderr.getvalue())

    def test_bare_down_lists_sessions_and_removes_them_on_enter(self):
        for name in ("zen", "arm"):
            self.record(name)
        with (
            patch("sys.stdin", io.StringIO("\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
            redirect_stderr(io.StringIO()) as stderr,
            patch.object(session, "playbook", side_effect=self.simulate_teardown),
        ):
            session.run("down", [])
        prompt = stderr.getvalue()
        self.assertEqual(prompt.partition("\n\n")[0].splitlines(), ["Machines selected for cleanup", "  arm", "  zen"])
        self.assertIn("make down ARGS='--name <name>'", prompt)
        self.assertIn("Press Enter", prompt)
        self.assertEqual(session.session_names(), [])

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": "", "PYTHON_COLORS": ""})
    def test_bare_down_highlights_session_names_on_a_color_terminal(self):
        with (
            patch("sys.stdin", io.StringIO("\n")) as stdin,
            patch.object(stdin, "isatty", return_value=True),
            redirect_stderr(io.StringIO()) as stderr,
            patch.object(stderr, "isatty", return_value=True),
        ):
            session.confirm_down_all(["arm", "zen"])
        self.assertEqual(stderr.getvalue().partition("\n\n")[0].splitlines(), [
            "Machines selected for cleanup", "  \033[1;34marm\033[0m", "  \033[1;34mzen\033[0m",
        ])

    def test_bare_down_cancels_on_text_whitespace_or_eof(self):
        self.record("arm")
        for response in ("no\n", " \t\n", ""):
            with (
                self.subTest(response=response),
                patch("sys.stdin", io.StringIO(response)) as stdin,
                patch.object(stdin, "isatty", return_value=True),
                redirect_stderr(io.StringIO()),
                self.assertRaises(session.SessionError),
            ):
                session.run("down", [])
            self.commands.assert_not_called()
            self.assertEqual(session.session_names(), ["arm"])

    def test_bare_down_requires_an_explicit_flag_without_a_terminal(self):
        self.record("arm")
        with patch("sys.stdin", io.StringIO("\n")), self.assertRaisesRegex(session.SessionError, "--all-sessions"):
            session.run("down", [])
        self.commands.assert_not_called()
        self.assertEqual(session.session_names(), ["arm"])

    def test_bootstrap_and_diagnostics_work_without_bootstrap_state(self):
        self.bootstrap_state.unlink()
        (self.bootstrap_state.parent / "terraform.tfvars.json").write_text("{}")
        for target in ("prepare-for-bootstrap", "check-quota", "list-machine-prices", "bootstrap"):
            self.commands.reset_mock()
            with self.subTest(target=target), redirect_stderr(io.StringIO()) as stderr:
                session.run(target, [])
                self.commands.assert_called()
                self.assertEqual(stderr.getvalue(), "")

    def test_bootstrap_targets_require_a_separator_before_terraform_options(self):
        for target in ("bootstrap", "unbootstrap"):
            with self.subTest(target=target), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as error:
                    session.run(target, ["-auto-approve"])
                self.assertEqual(error.exception.code, 2)
                self.assertIn("Terraform options after", stderr.getvalue())
                self.assertIn("-- -no-color", stderr.getvalue())
                self.commands.assert_not_called()
                self.assertFalse(session.LOCKS.exists())

    def test_bootstrap_targets_pass_native_options_only_to_the_final_terraform_command(self):
        (self.bootstrap_state.parent / "terraform.tfvars.json").write_text("{}")
        native = ["-auto-approve", "-var-file", "file with spaces.tfvars", "--"]
        for target, action in (("bootstrap", "apply"), ("unbootstrap", "destroy")):
            with self.subTest(target=target):
                self.commands.reset_mock()
                session.run(target, [])
                plain = [call.args[0] for call in self.commands.call_args_list]
                self.assertEqual(plain[-1], ["terraform", action])
                self.commands.reset_mock()
                session.run(target, ["--", *native])
                self.assertEqual([call.args[0] for call in self.commands.call_args_list], [
                    *plain[:-1], ["terraform", action, *native],
                ])

    def test_missing_session_never_launches_implicitly(self):
        for target in ("up", "status", "extend", "sync", "ssh", "down"):
            args = ["-n", "missing"] + (["-H", "1"] if target == "extend" else [])
            with self.assertRaises(session.SessionError) as error:
                session.run(target, args)
            self.assertIn("make status", str(error.exception))
            if target == "up":
                self.assertIn("Without `--type`", str(error.exception))
                self.assertIn("make list-machines", str(error.exception))
        with self.assertRaisesRegex(session.SessionError, "reserved"):
            session.run("up", ["-n", "default", "-t", "c9gd.medium"])
        self.commands.assert_not_called()

    def test_partial_state_reserves_name_and_empty_workspaces_do_not(self):
        session.directory("partial").mkdir(parents=True)
        session.state_file("empty").parent.mkdir(parents=True)
        session.state_file("old").parent.mkdir(parents=True)
        session.state_file("old").write_text('{"version":4,"outputs":{},"resources":[{"mode":"data"}]}')
        self.assertEqual(session.session_names(), ["partial"])
        with self.assertRaisesRegex(session.SessionError, "already exists"):
            session.run("up", ["-n", "partial", "-t", "c9gd.medium"])
        with self.assertRaisesRegex(session.SessionError, "incomplete"):
            session.run("up", ["-n", "partial"])
        self.commands.assert_not_called()

    def test_status_never_switches_to_details_without_a_selector(self):
        names = []
        for name in (None, "default", "arm.2"):
            if name is not None:
                self.record(name, private_key="hidden")
                names.append(name)
            session.run("status", [])
            argv = self.commands.call_args.args[0]
            self.assertIn("playbooks/overview.yml", argv)
            self.assertCountEqual(json.loads(argv[-1])["bench_known_sessions"], names)
            self.assertNotIn("hidden", argv[-1])
        session.run("status", ["-n", "default"])
        self.assertIn("playbooks/status.yml", self.commands.call_args.args[0])
        self.assertEqual(self.commands.call_args.kwargs["env"]["TF_WORKSPACE"], "default")
        self.assertEqual(session.directory("default"), session.INFRA / ".session")

    def test_ssh_uses_only_the_selected_config_and_preserves_the_remote_command(self):
        self.record("arm")
        folder = session.directory("arm")
        folder.mkdir(parents=True)
        config = folder / "ssh_config"
        config.touch()
        self.commands.return_value.returncode = 0
        with redirect_stderr(io.StringIO()):
            result = session.run("ssh", ["-n", "arm", "-tt", "--", "printf", "--", "-n", "remote"])
        self.assertEqual(result, 0)
        self.commands.assert_called_once_with(["ssh", "-F", config, "-tt", "--", "bench", "printf", "--", "-n", "remote"])

    def test_ssh_prints_a_cleanup_reminder_on_exit(self):
        self.record("arm")
        config = session.directory("arm") / "ssh_config"
        config.parent.mkdir(parents=True)
        config.touch()
        reminder = "If you're done, run `make down ARGS='--name arm'` to clean up."
        for returncode in (0, 7, 255):
            self.commands.reset_mock()
            self.commands.return_value.returncode = returncode
            with self.subTest(returncode=returncode), redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(session.run("ssh", ["-n", "arm"]), returncode)
                self.commands.assert_called_once_with(["ssh", "-F", config, "--", "bench"])
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue().splitlines().count(reminder), 1, stderr.getvalue())
                if returncode == 255:
                    self.assertIn("make status ARGS='--name arm'", stderr.getvalue())
                    self.assertIn("make up ARGS='--name arm --ssh-ip self-ip'", stderr.getvalue())

    def test_sessions_with_old_names_can_still_be_found_and_removed(self):
        self.record("arm-.old")
        self.assertEqual(session.session_names(), ["arm-.old"])
        with patch.object(session, "playbook", side_effect=self.simulate_teardown):
            session.run("down", ["-n", "arm-.old"])
        self.assertEqual(session.session_names(), [])

    def test_independent_launch_locks_and_exclusive_cleanup(self):
        with session.lock("project", shared=True), session.lock("session-arm"):
            with self.assertRaisesRegex(session.SessionError, "busy"):
                session.run("up", ["-n", "arm", "-t", "c9gd.medium"])
            with self.assertRaisesRegex(session.SessionError, "Another operation"):
                session.run("down", ["--all-sessions"])
            self.commands.assert_not_called()
            self.assertEqual(session.overview_records(), {"arm": {"busy": True}})
            session.run("up", ["-n", "intel", "-t", "c8i.large"])
        self.assertEqual(self.commands.call_args.kwargs["env"]["TF_WORKSPACE"], "intel")
        self.assertEqual(session.overview_records(), {})

    def test_preflight_precedes_all_destruction_and_cannot_be_skipped_by_native_options(self):
        for name in ("arm", "intel"):
            self.record(name)
        with patch.object(session, "playbook", side_effect=[None, None, subprocess.CalledProcessError(2, "preflight")]) as command:
            with self.assertRaises(subprocess.CalledProcessError):
                session.run("down", ["--all-sessions", "--", "-vv"])
        self.assertEqual(command.call_count, 3)
        self.assertEqual(command.call_args_list[0].kwargs["bench_known_session_names"], ["arm", "intel"])
        for call in command.call_args_list[1:]:
            self.assertEqual(call.args[1], [])
            self.assertTrue(call.kwargs["bench_preflight_only"])

    def test_bulk_cleanup_stops_at_first_failure_and_retains_remaining_sessions(self):
        for name in ("arm", "intel", "zen"):
            self.record(name)
        with patch.object(session, "playbook", side_effect=self.simulate_teardown) as command:
            with self.assertRaises(session.SessionError) as error:
                session.run("down", ["--all-sessions"])
        self.assertIn("Completed: arm", str(error.exception))
        self.assertIn("Still to verify: intel, zen", str(error.exception))
        self.assertEqual(session.session_names(), ["intel", "zen"])
        self.assertEqual(command.call_count, 6)

    def simulate_teardown(self, target, arguments, name=None, **variables):
        if target == "down" and not variables["bench_preflight_only"]:
            if name == "intel":
                raise subprocess.CalledProcessError(2, "destroy")
            session.state_file(name).unlink()
            folder = session.directory(name)
            if folder.exists():
                (folder / "ssh_config").unlink(missing_ok=True)
                folder.rmdir()

    def test_corrupt_or_mismatched_state_blocks_teardown_and_unbootstrap(self):
        self.record("arm", session_name="intel")
        self.record("working")
        self.assertEqual(session.overview_records()["arm"], {"invalid": True})
        self.assertEqual(session.overview_records()["working"]["instance_id"], "i-working")
        for state in ("mismatch", "corrupt"):
            if state == "corrupt":
                session.state_file("arm").write_text("{")
            for target, args in (("down", ["--all-sessions"]), ("down", ["-n", "arm"]), ("unbootstrap", [])):
                with self.assertRaises(session.SessionError):
                    session.run(target, args)
        self.commands.assert_not_called()

    def test_invalid_flags_do_not_reach_dependencies(self):
        with redirect_stderr(io.StringIO()):
            for target, args in (("down", ["-n", "arm", "--all-sessions"]), ("up", ["-n", "arm", "-vvv"])):
                with self.assertRaises(SystemExit):
                    session.run(target, args)
        self.commands.assert_not_called()
        self.assertFalse(session.LOCKS.exists())
