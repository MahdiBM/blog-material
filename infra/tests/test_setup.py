import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml


ANSIBLE = Path(__file__).resolve().parents[1] / "ansible"
SWIFT_VERSION = "6.7.8"
SWIFTLY_VERSION = "1.5.9"
WARMUP_STOPS = ["stop bench-swift-prefetch.service", "stop bench-swift-warmup.service"]


class PreparedSetupTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.toolchain = self.root / "toolchains" / SWIFT_VERSION / "usr" / "bin"
        self.toolchain.mkdir(parents=True)
        self.defect = self.root / "image-defect.json"

    def executable(self, path, script):
        path.write_text("#!/bin/bash\n" + script + "\n")
        path.chmod(0o700)

    def run_swift_tasks(self, tasks_from, **variables):
        playbook = self.root / "setup.yml"
        playbook.write_text(
            "- hosts: localhost\n"
            "  connection: local\n"
            "  gather_facts: false\n"
            "  tasks:\n"
            "    - ansible.builtin.include_role:\n"
            "        name: install_swift\n"
            f"        tasks_from: {tasks_from}\n"
        )
        return subprocess.run(
            [
                "ansible-playbook", "-i", "inventory/benchmark.yml", str(playbook),
                "-e", json.dumps({
                    "ansible_become": False,
                    "ansible_python_interpreter": sys.executable,
                    "bench_aws_profile": "test-profile",
                    "bench_session_dir": str(self.root),
                    "bench_session_outputs": {"instance_id": "i-builder", "image": {"id": "ami-tested"}},
                    "bench_swift_version": SWIFT_VERSION,
                    "bench_swiftly_version": SWIFTLY_VERSION,
                    "bench_swiftly_sha256": "a" * 64,
                    "install_swift__user": "ubuntu",
                    "install_swift__swiftly_home_dir": str(self.root),
                    "install_swift__swiftly_bin_dir": str(self.bin_dir),
                    "install_swift__swiftly_check": {"rc": 0, "stdout": SWIFTLY_VERSION},
                    "install_swift__env": {
                        "SWIFTLY_HOME_DIR": str(self.root),
                        "SWIFTLY_TOOLCHAINS_DIR": str(self.root / "toolchains"),
                        "SWIFTLY_BIN_DIR": str(self.bin_dir),
                    },
                    **variables,
                }),
            ],
            cwd=ANSIBLE, text=True, capture_output=True,
            env={**os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_HOME": str(self.root / "ansible-home")},
        )

    def test_prepared_session_accepts_matching_swiftly_without_compiler_probe(self):
        result = self.run_swift_tasks("verify-prepared.yml", bench_new_session=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.defect.exists())

    def test_confirmed_wrong_swiftly_pin_is_an_image_defect_in_a_new_session(self):
        result = self.run_swift_tasks(
            "verify-prepared.yml", bench_new_session=True, install_swift__swiftly_check={"rc": 0, "stdout": "1.1.0"},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        defect = json.loads(self.defect.read_text())
        self.assertEqual(defect["instance_id"], "i-builder")
        self.assertEqual(defect["image_id"], "ami-tested")
        self.assertEqual(defect["profile"], "test-profile")
        self.assertEqual(defect["reason"], f"Expected Swiftly {SWIFTLY_VERSION}, found 1.1.0")
        self.assertEqual(self.defect.stat().st_mode & 0o777, 0o600)

    def test_resumed_session_does_not_record_a_new_image_defect(self):
        result = self.run_swift_tasks(
            "verify-prepared.yml", bench_new_session=False, install_swift__swiftly_check={"rc": 0, "stdout": "1.1.0"},
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Expected Swiftly {SWIFTLY_VERSION}", result.stdout + result.stderr)
        self.assertFalse(self.defect.exists())

    def test_unconfirmed_swiftly_version_fails_without_recording_an_image_defect(self):
        for check in ({"rc": 1, "stdout": "1.1.0"}, {"rc": 0, "stdout": "unknown"}):
            with self.subTest(**check):
                result = self.run_swift_tasks(
                    "verify-prepared.yml", bench_new_session=True, install_swift__swiftly_check=check,
                )
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn(f"Expected Swiftly {SWIFTLY_VERSION}", output)
                self.assertFalse(self.defect.exists())

    def test_builder_installs_the_executable_swift_prefetch_helper(self):
        source = ANSIBLE / "roles/install_swift"
        configure = yaml.safe_load((source / "tasks/configure.yml").read_text())
        install = next(task for task in configure if "community.general.write_binary_file" in task)
        file = install["community.general.write_binary_file"]
        self.assertEqual((file["path"], file["owner"], file["group"]), ("/usr/bin/prefetch-swift", "root", "root"))
        destination = self.bin_dir / "prefetch-swift"
        file.update(path=str(destination), owner=str(os.getuid()), group=str(os.getgid()))
        role = self.root / "roles/install_swift"
        (role / "tasks").mkdir(parents=True)
        (role / "files").symlink_to(source / "files")
        (role / "tasks/configure.yml").write_text(json.dumps([install]))
        result = self.run_swift_tasks("configure.yml", bench_builder=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(destination.read_bytes(), (source / "files/prefetch-swift.sh").read_bytes())
        self.assertEqual(destination.stat().st_mode & 0o777, 0o755)

    def run_warmup_tasks(
        self, *arguments, timer_state="active", start_status=0, prefetch_status=0,
        stop_status=0, prefetch_stop_status=0, **variables,
    ):
        trace = self.root / "warmup-trace"
        trace.write_text("")
        self.executable(
            self.bin_dir / "systemctl",
            r"""
set -Eeuo pipefail
case "$1" in
  show)
    printf 'timer\n' >> "$WARMUP_TRACE"
    printf 'UnitFileState=enabled\nActiveState=%s\nTimersCalendar=OnCalendar=test UTC\n' "$TIMER_STATE"
    ;;
  is-active)
    test "$2" = --quiet
    test "$3" = bench-swift-warmup.service
    if ! grep -qx poll "$WARMUP_TRACE"; then
      printf 'poll\n' >> "$WARMUP_TRACE"
      exit 0
    fi
    printf 'poll\n' >> "$WARMUP_TRACE"
    exit 3
    ;;
  stop)
    printf 'stop %s\n' "$2" >> "$WARMUP_TRACE"
    case "$2" in
      bench-swift-warmup.service) exit "$STOP_STATUS" ;;
      bench-swift-prefetch.service) exit "$PREFETCH_STOP_STATUS" ;;
      *) exit 97 ;;
    esac
    ;;
  *) exit 97 ;;
esac
""",
        )
        self.executable(
            self.bin_dir / "systemd-run",
            r"""
set -Eeuo pipefail
printf 'start\n' >> "$WARMUP_TRACE"
printf '%s\n' "$@" >> "$WARMUP_TRACE"
if [[ "$*" == *--unit=bench-swift-prefetch.service* ]]; then
  exit "$PREFETCH_STATUS"
fi
exit "$START_STATUS"
""",
        )
        setup = ANSIBLE / "playbooks/setup.yml"
        [play] = yaml.safe_load(setup.read_text())
        first_timer_check = next(
            index for index, task in enumerate(play["pre_tasks"])
            if task.get("ansible.builtin.import_tasks") == "../tasks/check-deadline-timer.yml"
        )
        tasks = play["pre_tasks"][first_timer_check:]
        timer_tasks = yaml.safe_load((ANSIBLE / "tasks/check-deadline-timer.yml").read_text())
        timer_tasks[0]["check_mode"] = False
        timer = self.root / "check-deadline-timer.yml"
        timer.write_text(json.dumps(timer_tasks))
        for task in tasks:
            if "ansible.builtin.import_tasks" in task:
                task["ansible.builtin.import_tasks"] = str((setup.parent / task["ansible.builtin.import_tasks"]).resolve())
        tasks[0]["ansible.builtin.import_tasks"] = str(timer)
        swift = ANSIBLE / "roles/install_swift/tasks/main.yml"
        join = next(
            task for task in yaml.safe_load(swift.read_text())
            if task.get("ansible.builtin.import_tasks") == "stop-warmup.yml"
        )
        join["ansible.builtin.import_tasks"] = str(swift.with_name("stop-warmup.yml"))
        playbook = self.root / "warmup.yml"
        playbook.write_text(json.dumps([{
            "hosts": "localhost", "connection": "local", "gather_facts": False, "pre_tasks": tasks,
            "vars": play["vars"],
            "vars_files": [str(ANSIBLE / "roles/install_swift/defaults/main.yml")],
            "tasks": [join, {"ansible.builtin.debug": {"msg": "Swift verification reached"}, "tags": "always"}],
        }]))
        result = subprocess.run(
            ["ansible-playbook", "-i", "inventory/benchmark.yml", str(playbook), "-e", json.dumps({
                "ansible_become": False,
                "ansible_python_interpreter": sys.executable,
                "bench_session_outputs": {"deadline_calendar": "test"},
                "bench_session_image": {"mode": "ami", "swift_version": SWIFT_VERSION},
                "bench_new_session": True,
                "bench_additional_swift_toolchains": [],
                **variables,
            }), *arguments],
            cwd=ANSIBLE, text=True, capture_output=True,
            env={
                **os.environ,
                "ANSIBLE_NOCOLOR": "1",
                "ANSIBLE_HOME": str(self.root / "ansible-home"),
                "PATH": str(self.bin_dir) + os.pathsep + os.environ["PATH"],
                "WARMUP_TRACE": str(trace),
                "TIMER_STATE": timer_state,
                "START_STATUS": str(start_status),
                "PREFETCH_STATUS": str(prefetch_status),
                "STOP_STATUS": str(stop_status),
                "PREFETCH_STOP_STATUS": str(prefetch_stop_status),
            },
        )
        return result, trace.read_text().splitlines()

    def test_prepared_session_warms_up_after_the_timer_and_joins_before_swift_checks(self):
        role = yaml.safe_load((ANSIBLE / "roles/install_swift/tasks/main.yml").read_text())
        steps = [task.get("ansible.builtin.import_tasks") or task.get("register") for task in role]
        self.assertLess(steps.index("advisory.yml"), steps.index("stop-warmup.yml"))
        self.assertLess(steps.index("stop-warmup.yml"), steps.index("install_swift__swiftly_check"))
        self.assertLess(steps.index("stop-warmup.yml"), steps.index("extras.yml"))
        result, trace = self.run_warmup_tasks()
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(trace[:2], ["timer", "start"])
        second_start = trace.index("start", 2)
        warmup, prefetch = trace[2:second_start], trace[second_start + 1:trace.index("poll")]
        for command in (warmup, prefetch):
            self.assertIn("--collect", command)
            self.assertIn("--uid=ubuntu", command)
            self.assertIn("--working-directory=/", command)
        self.assertIn("--unit=bench-swift-warmup.service", warmup)
        self.assertIn("--property=RuntimeMaxSec=45s", warmup)
        self.assertEqual(warmup[-2:], ["/home/ubuntu/.local/share/swiftly/bin/swift", "--version"])
        self.assertIn("--unit=bench-swift-prefetch.service", prefetch)
        self.assertIn("--property=RuntimeMaxSec=20s", prefetch)
        self.assertIn("--property=TimeoutStopSec=1s", prefetch)
        self.assertIn("--property=Requisite=bench-swift-warmup.service bench-deadline.timer", prefetch)
        self.assertIn("--property=After=bench-swift-warmup.service bench-deadline.timer", prefetch)
        self.assertEqual(prefetch[-2:], [
            "/usr/bin/prefetch-swift", f"/home/ubuntu/.local/share/swiftly/toolchains/{SWIFT_VERSION}",
        ])
        self.assertEqual(trace[-4:], ["poll", "poll", *WARMUP_STOPS])
        self.assertLess(output.index("Warm up the Swift compiler"), output.index("Gather facts"))
        self.assertLess(output.index("Gather facts"), output.index("Prefetch the Swift compiler"))
        self.assertLess(output.index("Prefetch the Swift compiler"), output.index("Stop any remaining Swift compiler warm-up"))
        self.assertLess(output.index("Stop any remaining Swift compiler warm-up"), output.index("Swift verification reached"))

        result, trace_with_extras = self.run_warmup_tasks(bench_additional_swift_toolchains=["6.5-snapshot", "6.8.1"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(trace_with_extras, trace)

    def test_failed_start_or_invalid_version_skips_optional_work_and_still_cleans_up(self):
        for options, starts in (
            ({"start_status": 1}, 1),
            ({"bench_swift_version": "../unexpected"}, 1),
            ({"prefetch_status": 1}, 2),
        ):
            with self.subTest(options=options):
                result, trace = self.run_warmup_tasks(stop_status=5, prefetch_stop_status=5, **options)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertEqual(trace.count("start"), starts)
                self.assertNotIn("poll", trace)
                self.assertEqual(trace[-2:], WARMUP_STOPS)
                self.assertIn("Swift verification reached", output)

    def test_ineligible_sessions_skip_warming_the_compiler(self):
        for arguments, variables in (
            ((), {"bench_builder": True}),
            ((), {"bench_session_image": {"mode": "builder"}}),
            (("--tags", "install_swift"), {}),
            (("--tags", "verify"), {}),
            (("--skip-tags", "verify"), {}),
            (("--check",), {}),
        ):
            with self.subTest(arguments=arguments, variables=variables):
                result, trace = self.run_warmup_tasks(*arguments, **variables)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertEqual(trace, ["timer"], output)

    def test_resume_stops_a_leftover_warmup_without_starting_one(self):
        for stop_status in (0, 5):
            with self.subTest(stop_status=stop_status):
                result, trace = self.run_warmup_tasks(
                    "--tags", "verify", bench_new_session=False, stop_status=stop_status, prefetch_stop_status=stop_status,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(trace, ["timer", *WARMUP_STOPS])

    def test_warmup_cannot_bypass_a_failed_timer_check_or_stop(self):
        result, trace = self.run_warmup_tasks(timer_state="inactive")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(trace, ["timer"])
        for stops in ({"stop_status": 1}, {"prefetch_stop_status": 1, "stop_status": 5}):
            with self.subTest(stops=stops):
                result, trace = self.run_warmup_tasks(**stops)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertEqual(trace[-2:], WARMUP_STOPS)
                self.assertNotIn("Swift verification reached", output)

    def install_working_compiler(self):
        for executable in ("clang", "swift-package", "swiftc"):
            self.executable(self.toolchain / executable, "exit 0")
        for executable in ("swift", "swift-package", "swiftly"):
            self.executable(self.bin_dir / executable, "exit 0")
        self.executable(
            self.bin_dir / "swiftc",
            f"""
set -eu
test "$(cat .swift-version)" = {SWIFT_VERSION}
printf '%s\n' '#!/bin/sh' 'echo Swift is ready' > "$2"
chmod 0700 "$2"
""",
        )

    def test_working_compiler_skips_repair_and_preserves_the_probe_result(self):
        self.install_working_compiler()
        self.executable(self.bin_dir / "swiftly", "exit 97")
        result = self.run_swift_tasks(
            "verify-toolchain.yml", bench_builder=True, install_swift__verify_toolchain=SWIFT_VERSION,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_repaired_toolchain_must_pass_a_second_compiler_probe(self):
        tasks = self.root / "roles/install_swift/tasks"
        tasks.mkdir(parents=True)
        for name in ("verify-toolchain.yml", "probe-toolchain.yml"):
            (tasks / name).write_bytes((ANSIBLE / "roles/install_swift/tasks" / name).read_bytes())
        clang = self.toolchain / "clang"
        (tasks / "install-toolchains.yml").write_text(json.dumps([
            {"ansible.builtin.file": {"path": str(clang), "mode": "0700"}},
        ]))
        for works in (True, False):
            with self.subTest(works=works):
                self.install_working_compiler()
                self.executable(self.bin_dir / "swiftly", f'test "$*" = "uninstall --assume-yes {SWIFT_VERSION}"')
                clang.chmod(0o600)
                if not works:
                    self.executable(self.bin_dir / "swiftc", "echo 'repaired compiler failed' >&2; exit 1")
                result = self.run_swift_tasks("verify-toolchain.yml", install_swift__verify_toolchain=SWIFT_VERSION)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode == 0, works, output)
                if not works:
                    self.assertIn("repaired compiler failed", output)

    def test_swiftly_install_refuses_invalid_release_or_checksum_before_downloading(self):
        for override in ({"bench_swiftly_sha256": ""}, {"bench_swiftly_version": "1.2.0/../other"}):
            with self.subTest(**override):
                result = self.run_swift_tasks("install-swiftly.yml", ansible_facts={"architecture": "aarch64"}, **override)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("Swiftly installation requires an exact release and its SHA-256 checksum for aarch64.", output)
                self.assertNotIn("Download Swiftly archive", output)

    def test_fresh_swiftly_install_checks_the_initialized_binary(self):
        installer = self.root / "swiftly-aarch64" / "swiftly"
        installer.parent.mkdir()
        self.executable(
            installer,
            f"""
set -eu
case "$*" in
  'init --assume-yes --no-modify-profile --skip-install --quiet-shell-followup')
    touch "$SWIFTLY_HOME_DIR/config.json"
    mv "$0" "$SWIFTLY_BIN_DIR/swiftly"
    ;;
  --version)
    test -f "$SWIFTLY_HOME_DIR/config.json"
    touch "$SWIFTLY_HOME_DIR/version-checked"
    printf '%s\\n' '{SWIFTLY_VERSION}'
    ;;
  *) exit 97 ;;
esac
""",
        )
        source = ANSIBLE / "roles/install_swift/tasks/install-swiftly.yml"
        [install] = yaml.safe_load(source.read_text().replace("/tmp/swiftly-", f"{self.root}/swiftly-"))
        install["block"] = [task for task in install["block"] if "ansible.builtin.command" in task]
        fixture = self.root / "roles/install_swift/tasks/install.yml"
        fixture.parent.mkdir(parents=True)
        fixture.write_text(json.dumps([install]))
        result = self.run_swift_tasks("install.yml", ansible_facts={"architecture": "aarch64"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "version-checked").exists())
        self.assertTrue((self.bin_dir / "swiftly").exists())

    def test_moving_selector_reuses_the_cached_default(self):
        self.executable(
            self.bin_dir / "swiftly",
            f"""
set -eu
case "$*" in
  'list --format json'|'list-available 6.7 --format json')
    printf '%s\n' '{{"toolchains":[{{"version":{{"name":"{SWIFT_VERSION}"}},"isDefault":true}}]}}'
    ;;
  *) echo "unexpected Swiftly command $*" >&2; exit 97 ;;
esac
""",
        )
        result = self.run_swift_tasks("extras.yml", bench_additional_swift_toolchains=["6.7", SWIFT_VERSION])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_cached_extra_toolchain_skips_the_compiler_probe(self):
        self.executable(
            self.bin_dir / "swiftly",
            """
test "$*" = "list --format json" || exit 97
echo '{"toolchains":[{"version":{"name":"6.6.1"},"isDefault":false}]}'
""",
        )
        result = self.run_swift_tasks("extras.yml", bench_additional_swift_toolchains=["6.6.1"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_package_upgrade_message_appears_only_when_upgrading(self):
        role = ANSIBLE / "roles/prepare_machine/tasks"
        provision = next(
            task for task in yaml.safe_load((role / "main.yml").read_text())
            if task.get("ansible.builtin.import_tasks") == "provision.yml"
        )
        fixture = self.root / "provision.yml"
        tasks = []
        for task in yaml.safe_load((role / "provision.yml").read_text()):
            if "update" not in task.get("tags", []):
                continue
            if "ansible.builtin.apt" in task:
                del task["ansible.builtin.apt"]
                task["ansible.builtin.command"] = "/usr/bin/true"
            else:
                self.assertIn("ansible.builtin.debug", task)
            tasks.append(task)
        fixture.write_text(json.dumps(tasks))
        provision["ansible.builtin.import_tasks"] = str(fixture)
        playbook = self.root / "prepare.yml"
        playbook.write_text(json.dumps([{
            "hosts": "localhost", "connection": "local", "gather_facts": False, "tasks": [provision],
        }]))
        for builder, check in ((False, False), (True, False), (True, True)):
            with self.subTest(builder=builder, check=check):
                result = subprocess.run(
                    ["ansible-playbook", "-i", "inventory/benchmark.yml", str(playbook), "-e", json.dumps({
                        "ansible_python_interpreter": sys.executable, "bench_builder": builder,
                    }), *(["--check"] if check else [])],
                    cwd=ANSIBLE, text=True, capture_output=True,
                    env={**os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_HOME": str(self.root / "ansible-home")},
                )
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, output)
                self.assertEqual(output.count("Upgrading packages…"), int(builder and not check), output)

    def test_masking_background_units_retries_ssh_and_reports_the_unreachable_unit(self):
        source = ANSIBLE / "roles/prepare_machine/tasks/provision.yml"
        mask_units = next(task for task in yaml.safe_load(source.read_text()) if "ansible.builtin.systemd_service" in task)
        playbook = self.root / "prepare.yml"
        playbook.write_text(json.dumps([{
            "hosts": "fixture", "connection": "ssh", "gather_facts": False, "become": True, "tasks": [mask_units],
        }]))
        ssh = self.bin_dir / "ssh"
        trace = self.root / "ssh.log"
        self.executable(ssh, r"""
printf '%s\n' "$*" >> "$TEST_SSH_TRACE"
printf 'test connection closed\n' >&2
exit 255
""")
        result = subprocess.run(
            ["ansible-playbook", "-i", "fixture,", str(playbook), "-e", json.dumps({
                "ansible_user": "ubuntu", "ansible_python_interpreter": "/usr/bin/python3",
                "ansible_ssh_executable": str(ssh), "prepare_machine_masked_units": ["first.timer", "second.service"],
            })],
            cwd=ANSIBLE, text=True, capture_output=True,
            env={
                **os.environ, "ANSIBLE_NOCOLOR": "1", "ANSIBLE_HOME": str(self.root / "ansible-home"),
                "TEST_SSH_TRACE": str(trace),
            },
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 4, output)
        attempts = trace.read_text().splitlines()
        self.assertEqual(len(attempts), 2, attempts)
        for attempt in attempts:
            self.assertIn("ConnectTimeout=30", attempt.split())
        self.assertIn("first.timer", output)
        self.assertIn("test connection closed", output)
        self.assertNotIn("second.service", output)
        self.assertNotIn("All items completed", output)

    def run_sanitation_guard(self, instance_id):
        self.executable(
            self.bin_dir / "curl",
            r"""
set -eu
[[ $1 == -q && $2 == --noproxy && $3 == '*' && $4 == --fail &&
   $5 == --silent && $6 == --show-error && $7 == --max-time && $8 == 3 ]]
shift 8
case "$*" in
  '--request PUT --header X-aws-ec2-metadata-token-ttl-seconds: 60 http://169.254.169.254/latest/api/token')
    printf '%s\n' test-token
    ;;
  '--header X-aws-ec2-metadata-token: test-token http://169.254.169.254/latest/dynamic/instance-identity/document')
    printf '{"accountId":"123456789012","imageId":"ami-source","instanceId":"%s","region":"us-east-2"}\n' "$TEST_INSTANCE_ID"
    ;;
  *) echo "unexpected metadata request $*" >&2; exit 97 ;;
esac
""",
        )
        jq = self.bin_dir / "jq"
        jq.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "marker, *arguments = sys.argv[1:]\n"
            "assert marker == '-e' and arguments[-1] == "
            "'.accountId == $account and .imageId == $image and .instanceId == $instance and .region == $region'\n"
            "labels = {'account': 'accountId', 'image': 'imageId', 'instance': 'instanceId', 'region': 'region'}\n"
            "expected = {}\n"
            "for flag, key, value in zip(arguments[:-1:3], arguments[1:-1:3], arguments[2:-1:3], strict=True):\n"
            "    assert flag == '--arg'\n"
            "    expected[labels[key]] = value\n"
            "assert len(expected) == 4\n"
            "sys.exit(json.load(sys.stdin) != expected)\n"
        )
        jq.chmod(0o700)
        self.executable(self.bin_dir / "getent", "printf '%s\\n' 'ubuntu:x:1000:1000::/different/home:/bin/bash'")
        self.executable(self.bin_dir / "systemctl", "echo 'unexpected mutation' >&2; exit 97")
        return subprocess.run(
            [ANSIBLE / "roles/prepare_machine/files/sanitize-image.sh"],
            text=True, capture_output=True,
            env={
                **os.environ,
                "PATH": str(self.bin_dir) + os.pathsep + os.environ["PATH"],
                "BENCHMARK_USER": "ubuntu",
                "BENCHMARK_CHECKOUT": "mahdibm-materials",
                "BUILDER_ACCOUNT_ID": "123456789012",
                "BUILDER_IMAGE_ID": "ami-source",
                "BUILDER_INSTANCE_ID": "i-builder",
                "BUILDER_REGION": "us-east-2",
                "TEST_INSTANCE_ID": instance_id,
            },
        )

    def test_sanitation_rejects_a_different_instance_id(self):
        result = self.run_sanitation_guard("i-different")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("EC2 instance identity does not match", result.stderr)
        self.assertNotIn("unexpected", result.stderr)

    def test_sanitation_rejects_an_unexpected_home_on_the_verified_instance(self):
        result = self.run_sanitation_guard("i-builder")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("The builder does not have the expected Ubuntu home directory", result.stderr)
        self.assertNotIn("unexpected", result.stderr)
