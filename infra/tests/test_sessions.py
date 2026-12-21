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
from infra.ansible.playbooks.filter_plugins import terminal


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        infra = Path(temp.name) / "infra"
        terraform = infra / "terraform"
        bootstrap = terraform / "bootstrap"
        bootstrap.mkdir(parents=True)
        self.config = infra / "config.json"
        self.config.write_bytes((Path(__file__).resolve().parents[1] / "config.json").read_bytes())
        self.policy_id = json.loads(self.config.read_bytes())["bootstrap"]["policy_id"]
        prefix, version = self.policy_id.rsplit("-v", 1)
        self.other_policy_id = f"{prefix}-v{int(version) + 1}"
        self.bootstrap_state = bootstrap / "terraform.tfstate"
        self.local_config = infra / "config.local.json"
        self.settings = {
            "alerts_email": "alerts@example.org", "monthly_budget_usd": 17,
            "additional_budget_alerts_usd": [3.5, 8],
        }
        self.local_config.write_text(json.dumps({"bootstrap": self.settings}))
        self.record_bootstrap({"Id": self.policy_id})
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

    def record_partial(self, name, resources, outputs=None):
        state = session.state_file(name)
        state.parent.mkdir(parents=True, exist_ok=True)
        data = {"version": 4, "resources": resources}
        if outputs is not None:
            data["outputs"] = {key: {"value": value} for key, value in outputs.items()}
        state.write_text(json.dumps(data))

    def test_session_record_preserves_partial_prices_and_accepts_older_sessions(self):
        prices = {"disk_hourly_usd": "0.002150537634408602150537634409", "ipv4_hourly_usd": None}
        self.record("arm", additional_prices=prices)
        self.record("default")
        self.assertEqual(session.session_record("arm")["additional_prices"], prices)
        self.assertNotIn("additional_prices", session.session_record("default"))

    def test_interrupted_apply_identifies_the_builder_from_the_matching_instance(self):
        name = "ami-builder-x86-abc123def456"
        self.record(name)
        state = session.state_file(name)
        data = json.loads(state.read_bytes())
        tags = {"mahdibm-materials-purpose": "builder", "mahdibm-materials-build-id": "abc123def456"}
        data["resources"] = [{
            "mode": "managed", "type": "aws_instance", "name": "bench",
            "instances": [{"attributes": {"id": f"i-{name}", "ami": "ami-00000001", "tags": tags}}],
        }]
        state.write_text(json.dumps(data))
        self.assertEqual(session.separate_sessions(), ([], [name]))
        self.assertEqual(session.session_record(name)["image"]["build_id"], "abc123def456")
        data["outputs"] = {}
        state.write_text(json.dumps(data))
        self.assertEqual(session.separate_sessions(), ([], [name]))
        self.assertNotIn("instance_id", session.session_record(name))

    def test_unreadable_builder_record_warns_without_preventing_the_aws_inventory(self):
        (session.INFRA / ".amis").mkdir()
        (session.INFRA / ".amis" / "operation.json").write_text("{")
        with redirect_stderr(io.StringIO()) as stderr:
            session.run("status", [])
        self.assertIn("Cannot verify interrupted maintenance", stderr.getvalue())
        self.assertIn("playbooks/overview.yml", self.commands.call_args.args[0])
        with self.assertRaises(session.maintenance.MaintenanceError):
            session.run("up", ["-n", "test", "-t", "c9g.large"])

    def test_existing_sessions_use_the_recorded_root_disk_even_without_a_size_output(self):
        self.record("default")
        state = session.state_file("default")
        data = json.loads(state.read_text())
        data["resources"] = [{
            "mode": "managed", "type": "aws_instance", "name": "bench",
            "instances": [
                {"attributes": {"id": "i-default", "root_block_device": [{"volume_size": 30, "volume_id": "vol-00000001"}]}},
                {"attributes": {"id": "i-other", "root_block_device": [{"volume_size": 32}]}},
            ],
        }]
        state.write_text(json.dumps(data))
        record = session.overview_records()["default"]
        self.assertEqual(record["root_volume_size_gib"], 30)
        self.assertEqual(record["root_volume_id"], "vol-00000001")
        self.assertNotIn("root_volume_id", session.session_record("default"))
        session.run("status", ["-n", "default"])
        self.assertEqual(json.loads(self.commands.call_args.args[0][-1])["bench_recorded_volume_size_gib"], 30)
        self.record("arm", root_volume_size_gib=32)
        self.assertEqual(session.session_record("arm")["root_volume_size_gib"], 32)

    def test_overview_reports_the_saved_instance_when_apply_has_no_outputs(self):
        instance_id = "i-00000000000000001"
        resource = {
            "mode": "managed", "type": "aws_instance", "name": "bench",
            "instances": [{"attributes": {
                "id": instance_id, "arn": f"arn:aws:ec2:us-east-2:123456789012:instance/{instance_id}",
                "instance_type": "c9g.large", "availability_zone": "us-east-2a", "ami": "ami-00000001",
                "instance_market_options": [{"market_type": "spot"}],
                "root_block_device": [{"volume_size": 30, "volume_id": "vol-00000001"}],
            }}],
        }
        expected = {"instance_hint": {
            "instance_id": instance_id, "account_id": "123456789012", "region": "us-east-2",
            "instance_type": "c9g.large", "availability_zone": "us-east-2a", "market": "spot",
            "image": {"id": "ami-00000001"},
            "root_volume_size_gib": 30, "root_volume_id": "vol-00000001",
        }}
        self.record_partial("arm", [resource], outputs={})
        self.assertEqual(session.overview_records(), {"arm": expected})
        self.assertEqual(session.session_record("arm"), {})
        self.record_partial("arm", [resource], outputs={"instance_id": None})
        self.assertEqual(session.overview_records(), {"arm": expected})
        self.record_partial("arm", [resource])
        self.assertEqual(session.overview_records(), {"arm": expected})

    def test_overview_uses_only_the_current_unambiguous_root_instance(self):
        instance = {"attributes": {"id": "i-00000001"}}
        other = {"attributes": {"id": "i-00000002"}}
        resource = {"mode": "managed", "type": "aws_instance", "name": "bench", "instances": [instance]}
        unrelated = [
            {**resource, "module": "module.other", "instances": [other]},
            {**resource, "name": "other", "instances": [other]},
            {**resource, "mode": "data", "instances": [other]},
        ]
        self.record_partial("arm", [*unrelated, {**resource, "instances": [instance, {**other, "deposed": "old"}]}], outputs={})
        self.assertEqual(session.overview_records(), {"arm": {"instance_hint": {"instance_id": "i-00000001"}}})
        for instances in ([instance, other], [{**instance, "deposed": "old"}], [{"attributes": {
            "id": "i-00000001", "tags_all": {"mahdibm-materials-session-costs": "other"},
        }}]):
            with self.subTest(instances=instances):
                self.record_partial("arm", [{**resource, "instances": instances}], outputs={})
                self.assertEqual(session.overview_records(), {"arm": {}})

    def test_overview_uses_aws_data_from_the_instance_provider(self):
        provider = 'provider["registry.terraform.io/hashicorp/aws"]'
        self.record_partial("arm", [
            {"mode": "managed", "type": "aws_instance", "name": "bench", "provider": provider,
             "instances": [{"attributes": {"id": "i-00000001", "instance_market_options": []}}]},
            {"mode": "data", "type": "aws_caller_identity", "name": "current", "provider": provider,
             "instances": [{"attributes": {"account_id": "123456789012"}}]},
            {"mode": "data", "type": "aws_region", "name": "current", "provider": f"{provider}.other",
             "instances": [{"attributes": {"region": "eu-west-1"}}]},
        ], outputs={})
        self.assertEqual(session.overview_records()["arm"]["instance_hint"], {
            "instance_id": "i-00000001", "account_id": "123456789012", "market": "on-demand",
        })

    def test_overview_reports_only_the_pending_instance_for_the_recorded_build(self):
        build_id = "abc123def456"
        name = f"ami-builder-x86-{build_id}"
        context = {"account": "123456789012", "region": "us-east-2", "profile": "mahdibm-materials"}
        session.maintenance.record_operations(session.INFRA, context, {"x86_64": {"workspace": name, "build_id": build_id}})
        pending = {"workspace": name, "build_id": build_id, "phase": "cleaned", "source": {"id": "ami-00000001"},
                   "instance_id": "i-00000001", "image_id": None, "snapshot_id": None}
        with patch.object(session.Images, "state", return_value={"pending": {"x86_64": pending}}):
            record = session.overview_records()[name]
            self.assertTrue(record["needs_recovery"])
            image = {"mode": "builder", "build_id": build_id, "id": "ami-00000001", "source_id": "ami-00000001"}
            self.assertEqual(record["image"], image)
            self.assertEqual(record["instance_hint"], {
                "instance_id": "i-00000001", "account_id": "123456789012", "region": "us-east-2", "image": image,
            })
            self.assertIsNone(session.session_record(name))
            pending["workspace"] = f"ami-builder-arm-{build_id}"
            self.assertNotIn("instance_hint", session.overview_records()[name])
            pending["workspace"], pending["instance_id"] = name, None
            record = session.overview_records()[name]
            self.assertEqual(record["image"], image)
            self.assertNotIn("instance_hint", record)
            pending["instance_id"] = "i-00000001"
            self.record_partial(name, [{
                "mode": "managed", "type": "aws_instance", "name": "bench", "instances": [{"attributes": {
                    "id": "i-00000002", "tags": {"mahdibm-materials-purpose": "builder", "mahdibm-materials-build-id": build_id},
                }}],
            }], outputs={})
            record = session.overview_records()[name]
            self.assertNotIn("image", record)
            self.assertEqual(record["instance_hint"], {
                "instance_id": "i-00000002", "image": {"mode": "builder", "build_id": build_id},
            })

    def test_status_reports_a_pending_capture_even_if_the_owner_record_is_missing(self):
        build_id = "abc123def456"
        name = f"ami-builder-x86-{build_id}"
        images = session.Images("123456789012", "us-east-2", infra=session.INFRA)
        pending = {
            "workspace": name, "architecture": "x86_64", "build_id": build_id, "phase": "planned", "started_at": "today",
            "source": {"id": "ami-00000001", "boot_mode": "uefi-preferred"}, "inputs": {"hash": "a" * 64, "components": {}},
            "image_id": None, "snapshot_id": None, "instance_id": None,
        }
        with images.edit() as state:
            state["pending"]["x86_64"] = pending
        with session.lock(f"session-{name}"):
            entry = session.overview_records()[name]
        self.assertTrue(entry["busy"])
        self.assertTrue(entry["needs_recovery"])
        self.assertIn("owner unknown", entry["operation"])
        self.assertIn("planned", entry["operation"])
        self.assertNotIn("instance_hint", entry)
        images.update(build_id, phase="creating", instance_id="i-00000001", image_id="ami-00000002", snapshot_id="snap-00000001")
        entry = session.overview_records()[name]
        self.assertNotIn("busy", entry)
        self.assertEqual(entry["instance_hint"]["instance_id"], "i-00000001")
        self.assertIn("creating · ami-00000002 · snap-00000001", entry["operation"])
        self.assertIsNone(session.session_record(name))
        self.assertFalse(session.maintenance.read_operations(session.INFRA))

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

    def test_new_launch_cannot_skip_or_override_selection(self):
        for native in (["--start-at-task", "Launch the instance"], ["--step"], ["-e", "bench_builder=true"],
                       ["--extra-vars=up_image=ami-1234"], ["--skip-tags=always"], ["--limit", "localhost"],
                       ["--limit=localhost"], ["-l", "localhost"], ["-llocalhost"]):
            with self.subTest(native=native), self.assertRaisesRegex(session.SessionError, "launch checks"):
                session.run("up", ["-n", "new", "-t", "c7i.large", "--", *native])
        self.commands.assert_not_called()

    def test_bulk_cleanup_excludes_verified_builders_and_named_cleanup_still_works(self):
        builder = "ami-builder-arm-abc123def456"
        second = "ami-builder-x86-123456abcdef"
        self.record(builder, image={"mode": "builder", "build_id": "abc123def456"})
        self.record(second, image={"mode": "builder", "build_id": "123456abcdef"})
        self.record("ami-test")
        for target, args in (("up", []), ("extend", ["-H", "1"]), ("ssh", []), ("sync", [])):
            with self.subTest(target=target), self.assertRaisesRegex(session.SessionError, "image builder"):
                session.run(target, ["-n", builder, *args])
        with patch.object(session, "playbook", side_effect=self.simulate_teardown) as command:
            with redirect_stdout(io.StringIO()) as output:
                session.run("down", ["--all-sessions"])
            self.assertIn(f"Skipping AMI builders ({builder}, {second})", output.getvalue())
            self.assertEqual(session.session_names(), [builder, second])
            for index, name in enumerate((builder, second), 1):
                self.assertEqual(command.call_args_list[index].args, ("down", [], name))
                self.assertTrue(command.call_args_list[index].kwargs["bench_preflight_only"])
            session.run("down", ["-n", builder])
            self.assertEqual(session.session_names(), [second])
            session.run("down", ["-n", second])
            self.assertEqual(session.session_names(), [])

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
                self.record_bootstrap({"Id": self.other_policy_id} if state == "outdated" else {})
            for target, args in commands:
                with self.subTest(state=state, target=target, args=args):
                    with self.assertRaises(session.SessionError) as error:
                        session.run(target, args)
                    if state != "malformed":
                        self.assertIn("make bootstrap", str(error.exception))
                    self.commands.assert_not_called()

    def test_existing_sessions_remain_accessible_with_outdated_bootstrap(self):
        self.record_bootstrap({"Id": self.other_policy_id})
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

    def test_bootstrap_version_check_ignores_the_local_policy_id(self):
        self.local_config.write_text(json.dumps({"bootstrap": self.settings | {"policy_id": self.other_policy_id}}))
        session.check_bootstrap("up")
        self.record_bootstrap({"Id": self.other_policy_id})
        with self.assertRaisesRegex(session.SessionError, "saved bootstrap version differs"):
            session.check_bootstrap("up")

    def test_malformed_config_does_not_block_session_cleanup(self):
        for path, args in ((self.config, ["-n", "arm"]), (self.local_config, ["--all-sessions"])):
            contents = path.read_bytes()
            path.chmod(0o600)
            path.write_text("{")
            self.record("arm")
            with self.subTest(config=path.name), redirect_stderr(io.StringIO()), patch.object(
                session, "playbook", side_effect=self.simulate_teardown,
            ):
                session.run("down", args)
                self.assertIsNone(session.session_record("arm"))
                self.assertEqual(path.read_text(), "{")
            path.write_bytes(contents)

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
            with (
                self.subTest(target=target),
                patch.object(session, "playbook", side_effect=subprocess.CalledProcessError(2, target)) as command,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    session.run(target, ["-n", "arm"])
                self.assertFalse(Path(command.call_args.kwargs["bench_sync_workspace"]).exists())
                self.assertEqual("without a termination deadline" in stderr.getvalue(), target == "up")

    def test_bulk_cleanup_warns_once_with_outdated_bootstrap(self):
        self.record_bootstrap({"Id": self.other_policy_id})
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
        self.assertEqual(prompt.partition("\n\n")[0].splitlines(), ["Benchmark sessions selected for cleanup", "  arm", "  zen"])
        self.assertIn("make down ARGS='--name <name>'", prompt)
        self.assertIn("Press Enter to confirm cleanup of all listed sessions or Ctrl+C to cancel.", prompt)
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
            "Benchmark sessions selected for cleanup", "  \033[1;34marm\033[0m", "  \033[1;34mzen\033[0m",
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
        def apply(command, **kwargs):
            if command[:2] == ["terraform", "apply"]:
                self.record_bootstrap({"Id": self.policy_id})

        self.commands.side_effect = apply
        self.enterContext(patch.object(session, "read_playbook_result", return_value={}))
        reconcile = self.enterContext(patch.object(session, "reconcile_images"))
        self.bootstrap_state.unlink()
        for target in ("prepare-for-bootstrap", "check-quota", "list-machine-prices", "bootstrap"):
            self.commands.reset_mock()
            with self.subTest(target=target), redirect_stderr(io.StringIO()) as stderr:
                session.run(target, [])
                self.commands.assert_called()
                self.assertEqual(stderr.getvalue(), "")
        reconcile.assert_called_once_with({}, False, "self-ip")

    def test_bootstrap_passes_only_budget_and_alerts_to_terraform(self):
        self.enterContext(patch.object(session, "read_playbook_result", return_value={}))
        reconcile = self.enterContext(patch.object(session, "reconcile_images"))
        self.local_config.write_text(json.dumps({
            "bootstrap": self.settings | {"policy_id": self.other_policy_id}, "root_volume_size_gib": 32,
        }))
        with patch.dict(os.environ):
            os.environ.pop("TF_VAR_policy_id", None)
            session.run("bootstrap", ["--ssh-ip", "192.0.2.3/32", "--", "-auto-approve"])
        reconcile.assert_called_once_with({}, True, "192.0.2.3/32")
        invocation, = (call for call in self.commands.call_args_list if call.args[0][:2] == ["terraform", "apply"])
        env = invocation.kwargs["env"]
        self.assertEqual(env["TF_VAR_alerts_email"], self.settings["alerts_email"])
        self.assertEqual(json.loads(env["TF_VAR_monthly_budget_usd"]), 17)
        self.assertEqual(json.loads(env["TF_VAR_additional_budget_alerts_usd"]), [3.5, 8])
        self.assertNotIn("TF_VAR_policy_id", env)
        self.assertNotIn("TF_VAR_root_volume_size_gib", env)
        self.assertNotIn(self.settings["alerts_email"], invocation.args[0])

    def test_bootstrap_targets_reject_auto_loaded_terraform_variable_files(self):
        for filename in ("terraform.tfvars", "terraform.tfvars.json", "budget.auto.tfvars", "budget.auto.tfvars.json"):
            with self.subTest(filename=filename):
                source = self.bootstrap_state.with_name(filename)
                source.touch()
                for target, message in (
                    ("bootstrap", "config.local.json"),
                    ("unbootstrap", "Move it out of the bootstrap directory"),
                ):
                    with self.subTest(target=target), self.assertRaisesRegex(session.SessionError, message):
                        session.run(target, ["--", "-auto-approve"])
                self.commands.assert_not_called()
                source.unlink()

    def test_bootstrap_refuses_concurrent_config_edits(self):
        self.enterContext(patch.object(session, "read_playbook_result", return_value={}))
        reconcile = self.enterContext(patch.object(session, "reconcile_images"))

        def apply(command, **kwargs):
            if command[:2] == ["terraform", "apply"]:
                self.local_config.write_text(json.dumps({"bootstrap": self.settings | {"monthly_budget_usd": 25}}))

        self.commands.side_effect = apply
        with self.assertRaisesRegex(session.SessionError, "changed while Terraform ran"):
            session.run("bootstrap", ["--", "-auto-approve"])
        reconcile.assert_not_called()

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
        self.enterContext(patch.object(session, "read_playbook_result", return_value={}))
        self.enterContext(patch.object(session, "reconcile_images"))
        native = ["-auto-approve", "-var-file", "file with spaces.tfvars"]
        explicit = [*native, "-no-color"]
        for target, action in (("bootstrap", "apply"), ("unbootstrap", "destroy")):
            for palette, color_args in (({}, ["-no-color"]), ({"progress": "34"}, [])):
                with self.subTest(target=target, color=bool(palette)), patch.object(terminal, "PALETTE", palette):
                    self.commands.reset_mock()
                    session.run(target, [])
                    plain = [call.args[0] for call in self.commands.call_args_list]
                    self.assertEqual(plain[-2:], [
                        ["terraform", "init", *color_args, "-input=false", "-lockfile=readonly"],
                        ["terraform", action, *color_args],
                    ])
                    for arguments, expected in ((native, [*color_args, *native]), (explicit, explicit)):
                        self.commands.reset_mock()
                        session.run(target, ["--", *arguments, "--"])
                        self.assertEqual([call.args[0] for call in self.commands.call_args_list], [
                            *plain[:-1], ["terraform", action, *expected, "--"],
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
