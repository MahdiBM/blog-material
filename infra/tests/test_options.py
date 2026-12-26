import json
import re
import shlex
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from infra.ansible import options
from infra.ansible.playbooks.filter_plugins import terminal


class SessionOptionsTests(unittest.TestCase):
    def assert_rejected(self, target, arguments, *, isatty=False):
        output = StringIO()
        with (
            patch.object(output, "isatty", return_value=isatty),
            redirect_stderr(output),
            self.assertRaises(SystemExit) as raised,
        ):
            options.parse_options(target, arguments)
        self.assertEqual(raised.exception.code, 2)
        return output.getvalue()

    def test_session_names_use_safe_workspace_segments(self):
        for name in ("default", "a", "0", "c9gd.main-7", "a" * 32):
            self.assertTrue(options.valid_session_name(name), name)
        for name in ("", ".", "..", "-a", "a-", ".a", "a.", "a..b", "a/b", "a_b", "A", "é", "a\n", "a" * 33):
            self.assertFalse(options.valid_session_name(name), repr(name))

    def test_up_accepts_valid_hostname_labels(self):
        for name in ("mach-c9gd.medium", "arm.1-west", "a--b", "0"):
            with self.subTest(name=name):
                self.assertEqual(options.parse_options("up", ["--name", name, "--type", "c9gd.medium"]), (
                    {"session_name": name, "type": "c9gd.medium"}, [],
                ))

    def test_up_rejects_hyphens_at_hostname_label_boundaries(self):
        for name in ("a-.b", "a.-b", "bad.-label.d"):
            with self.subTest(name=name):
                error = self.assert_rejected("up", ["--name", name, "--type", "c9gd.medium"])
                self.assertIn("usage: make up", error)

    def test_up_aliases_and_native_options(self):
        arguments = [
            "-n", "bench", "-tc9gd.medium", "-H=30", "-m", "on-demand", "-z", "us-east-2b",
            "-s", "192.0.2.1/24,2001:db8::/32", "--", "-vv", "-e", "value with spaces", "--", "-n",
        ]
        project, native = options.parse_options("up", arguments)
        self.assertEqual(project, {
            "session_name": "bench",
            "type": "c9gd.medium",
            "hours": "30",
            "market": "on-demand",
            "zone": "us-east-2b",
            "ssh_ip": "192.0.2.0/24,2001:db8::/32",
        })
        self.assertEqual(native, ["-vv", "-e", "value with spaces", "--", "-n"])
        resume = options.resume_arguments(arguments)
        self.assertEqual(resume, [
            "-n", "bench", "-s", "192.0.2.1/24,2001:db8::/32",
            "--", "-vv", "-e", "value with spaces", "--", "-n",
        ])
        self.assertEqual(options.parse_options("up", resume), (
            {"session_name": "bench", "ssh_ip": "192.0.2.0/24,2001:db8::/32"}, native,
        ))
        self.assertEqual(options.parse_options("up", ["--name=bench", "--hours=31"]), (
            {"session_name": "bench", "hours": "31"}, [],
        ))

    def test_up_rejects_removed_flags(self):
        for flag in ("-S", "--harden", "--no-harden", "--no-ami"):
            with self.subTest(flag=flag):
                self.assertIn(f"unrecognized arguments: {flag}", self.assert_rejected("up", ["-n", "bench", flag]))

    def test_up_rejects_ec2_mac_types(self):
        for instance_type in ("mac1.metal", "mac2-m2pro.metal", "mac-m4.metal"):
            with self.subTest(instance_type=instance_type):
                error = self.assert_rejected("up", ["-n", "bench", "--type", instance_type])
                self.assertIn("EC2 Mac instances are unsupported", error)
                self.assertIn("Dedicated Host for at least 24 hours", error)

    def test_up_accepts_non_mac_metal_type(self):
        self.assertEqual(options.parse_options("up", ["-n", "bench", "--type", "m5.metal"]), (
            {"session_name": "bench", "type": "m5.metal"}, [],
        ))

    def test_ssh_ranges_use_canonical_network_addresses(self):
        self.assertEqual(options.ssh_ranges("192.0.2.17/24,2001:0DB8:1:0::A/64"), "192.0.2.0/24,2001:db8:1::/64")
        self.assertEqual(options.ssh_ranges("192.0.2.17/32,2001:db8::a/128"), "192.0.2.17/32,2001:db8::a/128")
        self.assertEqual(options.ssh_ranges("self-ip"), "self-ip")

    def test_rejects_invalid_and_duplicate_up_options(self):
        for arguments in (
            ["--name=again"], ["-n"], ["--name="], ["-s="], ["--ssh-ip", "invalid"],
            ["--ssh-ip", "192.0.2.1"], ["--ssh-ip", "2001:db8::/32"], ["--ssh-ip", "192.0.2.1/33"],
            ["--ssh-ip", "192.0.2.1/24,2001:db8::/129"], ["--type", "invalid"], ["-t", "c9gd.medium", "-H", "31"],
            ["-m", "spot", "--market=spot"],
            ["-z", "not-a-zone"], ["--na", "bench"], ["-vv"],
        ):
            with self.subTest(arguments=arguments):
                self.assert_rejected("up", ["-n", "bench", *arguments])

    def test_extend_options(self):
        self.assertEqual(options.parse_options("extend", ["-n", "bench", "-H", "30"]), (
            {"session_name": "bench", "additional_hours": "30"}, [],
        ))
        for arguments in ([], ["-H", "0"], ["-H", "2", "--additional-hours", "2"], ["-H", "31"]):
            with self.subTest(arguments=arguments):
                self.assert_rejected("extend", ["-n", "bench", *arguments])

    def test_decimal_session_hours(self):
        for target, key in (("up", "hours"), ("extend", "additional_hours")):
            args = ["-n", "bench"]
            if target == "up":
                args.extend(["-t", "c9gd.medium"])
            flag = "--" + key.replace("_", "-")
            for hours in ("0.33", "0.3300", "0.50001", "1.0", "29.999", "30.00"):
                with self.subTest(target=target, hours=hours):
                    parsed, _ = options.parse_options(target, [*args, flag, hours])
                    self.assertEqual(parsed[key], hours)
            for hours in ("0.0", "0.27382", "0.3", "0.32999"):
                with self.subTest(target=target, hours=hours):
                    self.assertIn("at least 20 minutes", self.assert_rejected(target, [*args, flag, hours]))
            for hours in ("-0.1", "1.", "0.1.2", "NaN", "1e-2", "30.00001"):
                with self.subTest(target=target, hours=hours):
                    self.assert_rejected(target, [*args, "-H", hours])

    def test_session_selectors(self):
        for target in ("up", "extend", "sync", "ssh"):
            with self.subTest(target=target):
                error = self.assert_rejected(target, [])
                self.assertIn("--name NAME", error)
                self.assertIn("make status", error)
        self.assertEqual(options.parse_options("status", []), ({}, []))
        self.assertEqual(options.parse_options("status", ["-nbench"]), ({"session_name": "bench"}, []))
        self.assertEqual(options.parse_options("down", []), ({}, []))
        self.assert_rejected("down", ["--", "-v"])
        self.assertEqual(options.parse_options("down", ["--all-sessions", "--", "--check"]), (
            {"all_sessions": True}, ["--check"],
        ))
        for flag in ("-n", "--name"):
            with self.subTest(flag=flag):
                self.assert_rejected("down", [flag, "bench", "--all-sessions"])
        for arguments in (["--all-sessions", "--all-sessions"], ["--all-sessions=yes"]):
            with self.subTest(arguments=arguments):
                self.assert_rejected("down", arguments)
        self.assert_rejected("status", ["--all-sessions"])

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": "", "PYTHON_COLORS": ""})
    def test_up_errors_distinguish_usage_from_the_diagnostic(self):
        for arguments, reason in (
            ([], "pass --name NAME."),
            (["--market", "invalid"], "argument -m/--market: invalid choice"),
        ):
            with self.subTest(arguments=arguments):
                plain = self.assert_rejected("up", arguments)
                self.assertNotIn("\033", plain)
                colored = self.assert_rejected("up", arguments, isatty=True)
                self.assertIn("\033[1;36musage: make up", colored)
                self.assertIn("before \033[1;36m--\033[0m and Ansible options", colored)
                self.assertIn("e.g. \033[1;36m-- -v\033[0m.", colored)
                self.assertIn(f"make up: \033[1;31merror: {reason}", colored)
                if not arguments:
                    self.assertIn("`make status` to list sessions.", plain)
                    self.assertIn("\033[1;36mmake status\033[1;31m to list sessions.", colored)
                self.assertEqual(re.sub(r"\033\[[0-9;]+m", "", colored), plain.replace("`", ""))
                for setting in ({"NO_COLOR": "1"}, {"TERM": "dumb"}, {"PYTHON_COLORS": "0"}):
                    with patch.dict("os.environ", setting):
                        self.assertEqual(self.assert_rejected("up", arguments, isatty=True), plain)

    def test_rejects_the_previous_name_flag(self):
        self.assert_rejected("ssh", ["--session-name=bench"])
        self.assert_rejected("status", ["--session-name", "bench"])

    def test_errors_explain_option_boundaries(self):
        for target in ("up", "extend", "status", "down", "sync", "check-quota", "prepare-for-bootstrap"):
            with self.subTest(target=target):
                error = self.assert_rejected(target, ["-v"])
                self.assertIn("Ansible options after", error)
                self.assertIn("`-- -v`", error)
        error = self.assert_rejected("ssh", ["-n", "bench", "-n"])
        self.assertIn("`-n` selects a session", error)
        self.assertIn("`-o StdinNull=yes`", error)
        self.assertIn("the remote command after", error)

    def test_preflight_targets_only_accept_native_arguments_after_separator(self):
        for target in ("prepare-for-bootstrap", "check-quota", "list-machine-prices"):
            with self.subTest(target=target):
                self.assert_rejected(target, ["--check"])
                self.assert_rejected(target, ["--name", "bench"])
                self.assertEqual(options.parse_options(target, ["--", "--check"]), ({}, ["--check"]))

    def test_bootstrap_shares_ssh_ranges_and_preserves_terraform_arguments(self):
        native = ["-auto-approve", "-var-file=path with spaces.json"]
        self.assertEqual(options.parse_options("bootstrap", ["-s", "203.0.113.7/24,2001:db8::/32", "--", *native]), (
            {"ssh_ip": "203.0.113.0/24,2001:db8::/32"}, native,
        ))
        self.assertEqual(options.parse_options("bootstrap", ["--ssh-ip=self-ip"]), ({"ssh_ip": "self-ip"}, []))
        self.assertEqual(options.parse_options("bootstrap", ["--", *native]), ({}, native))
        for arguments in (["--ssh-ip", "2001:db8::/32"], ["-s", "self-ip", "--ssh-ip", "0.0.0.0/0"], native):
            with self.subTest(arguments=arguments):
                self.assert_rejected("bootstrap", arguments)
        for target in ("unbootstrap", "check-quota", "list-machine-prices", "prepare-for-bootstrap"):
            with self.subTest(target=target):
                self.assert_rejected(target, ["--ssh-ip", "self-ip"])

    def test_help_explains_creation_and_resume(self):
        output = StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            options.parse_options("up", ["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("--name NAME", output.getvalue())
        self.assertNotIn("--session-name", output.getvalue())
        self.assertIn("Create a session with --type or resume an existing session without it.", output.getvalue())

    def test_ssh_keeps_native_options_and_remote_args(self):
        self.assertEqual(options.parse_options("ssh", [
            "-vvt", "-o", "StdinNull=yes", "-i/path with spaces/key", "--name", "bench", "-L8080:localhost:80",
            "--", "printf", "%s", "--name", "-n", "--",
        ]), (
            {"session_name": "bench"}, ["-vvt", "-o", "StdinNull=yes", "-i/path with spaces/key", "-L8080:localhost:80"],
            ["printf", "%s", "--name", "-n", "--"],
        ))
        self.assertEqual(options.parse_options("ssh", ["--name=bench"]), ({"session_name": "bench"}, [], []))
        for arguments in (["-n", "again"], ["echo", "hello"], ["-i"], ["--all-sessions"], ["-vn"]):
            with self.subTest(arguments=arguments):
                self.assert_rejected("ssh", ["-n", "bench", *arguments])


class RetryCommandTests(unittest.TestCase):
    def test_replaces_flag_values_with_aliases_and_preserves_native_arguments(self):
        native = ["--", "-e", "foo=$bar and 'quoted'", "--", "--zone", "native"]
        arguments = ["-nbench", "-t", "c9gd.medium", "-z=us-east-2a", "-mspot", *native]
        with patch.dict("os.environ", {
            "BENCH_MAKE_TARGET": "up", "BENCH_SESSION_NAME": "bench", "BENCH_MAKE_ARGS": json.dumps(arguments),
        }, clear=True):
            command = terminal.bench_command("up", zone="us-east-2b", market="on-demand")
            switched = terminal.bench_command("status")
        command_args = shlex.split(command)
        self.assertEqual(command_args[:2], ["make", "up"])
        self.assertEqual(shlex.split(command_args[2].removeprefix("ARGS=").replace("$$", "$")), [
            "-nbench", "-t", "c9gd.medium", "-z=us-east-2b", "-mon-demand", *native,
        ])
        self.assertEqual(switched, "make status ARGS='--name bench'")

    def test_retry_keeps_one_name_and_leaves_native_arguments_alone(self):
        for flag in ("--name", "-n"):
            with self.subTest(flag=flag), patch.dict("os.environ", {
                "BENCH_MAKE_TARGET": "up", "BENCH_SESSION_NAME": "bench",
                "BENCH_MAKE_ARGS": json.dumps([f"{flag}=bench", "--", "--name", "native"]),
            }, clear=True):
                self.assertEqual(terminal.bench_command("up", zone="us-east-2b"),
                                 f"make up ARGS='{flag}=bench --zone us-east-2b -- --name native'")

    def test_converts_aggregate_retry_into_named_retry(self):
        with patch.dict("os.environ", {
            "BENCH_MAKE_TARGET": "down", "BENCH_SESSION_NAME": "bench",
            "BENCH_MAKE_ARGS": json.dumps(["--all-sessions", "--", "-vv"]),
        }, clear=True):
            self.assertEqual(terminal.bench_command("down"), "make down ARGS='--name bench -- -vv'")

    def test_original_make_overrides_remain_available_on_retry(self):
        with patch.dict("os.environ", {
            "BENCH_MAKE_TARGET": "extend", "BENCH_SESSION_NAME": "bench",
            "BENCH_MAKE_OVERRIDES": r"ARGS=-n\ bench\ -H\ 2\ --\ -vv",
        }, clear=True):
            self.assertEqual(terminal.bench_command("extend", additional_hours=1),
                             "make extend ARGS='-n bench -H 1 -- -vv'")
