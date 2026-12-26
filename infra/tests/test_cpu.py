import os
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path


TOOLS = Path(__file__).resolve().parents[1] / "ansible/roles/benchmark_tools/files"


class OnlineCPUTests(unittest.TestCase):
    def run_helper(self, output, **environment):
        with tempfile.TemporaryDirectory() as directory:
            commands = {
                "lscpu": """printf '%s' "$LSCPU_OUTPUT"; exit "${LSCPU_EXIT:-0}" """,
                "renice": "exit 0",
                "taskset": """printf '%s\\n' "$@" """,
                "chrt": """printf '%s\\n' "$@" """,
            }
            for name, body in commands.items():
                path = Path(directory) / name
                path.write_text("#!/usr/bin/env bash\n" + body + "\n")
                path.chmod(0o700)
            bash_env = Path(directory) / "limits"
            bash_env.write_text("ulimit() { printf '80\\n'; return 0; }\n")
            return subprocess.run(
                [TOOLS / "run-with-priority.sh", "benchmark"],
                env={
                    "PATH": directory + os.pathsep + os.environ["PATH"],
                    "BASH_ENV": str(bash_env),
                    "LSCPU_OUTPUT": output,
                    **environment,
                },
                capture_output=True, text=True,
            )

    def test_single_cpu_and_non_contiguous_cpus(self):
        for output, prefix in [("0", []), ("0\n2\n7", ["--cpu-list", "2,7", "chrt"])]:
            result = self.run_helper("# CPU\n" + output)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [*prefix, "--fifo", "80", "benchmark"])

    def test_discovery_errors_never_run_the_command(self):
        for output, code in [("0", "1"), ("# CPU", "0"), ("0\nbad", "0"), ("2", "0")]:
            result = self.run_helper(output, LSCPU_EXIT=code)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

    def test_explicit_override_skips_discovery(self):
        result = self.run_helper("", LSCPU_EXIT="1", BENCHMARK_CPUS="1,3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[:2], ["--cpu-list", "1,3"])


class PerfModeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cpu = self.root / "cpu"
        self.latency = self.root / "cpu_dma_latency"
        self.sudo_log = self.root / "sudo.log"
        self.sudo_log.touch()
        self.script = self.root / "perf-mode"
        self.script.write_text(
            (TOOLS / "perf-mode.sh").read_text()
            .replace("/sys/devices/system/cpu", str(self.cpu))
            .replace("/dev/cpu_dma_latency", str(self.latency))
        )
        self.script.chmod(0o700)
        sudo = self.root / "sudo"
        sudo.write_text(
            "#!/usr/bin/env bash\n"
            """printf '%s\\n' "$*" >> "$SUDO_LOG"
if [[ ${2:-} == /usr/bin/tee ]]; then
  cat >> "$SUDO_LOG"
fi
"""
        )
        sudo.chmod(0o700)

    def write_cpu(self, path, value):
        path = self.cpu / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{value}\n")
        return path

    def run_helper(self, *args):
        return subprocess.run(
            [self.script, *args],
            env={
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "SUDO_LOG": str(self.sudo_log),
            },
            capture_output=True, encoding="utf-8",
        )

    def assert_mode(self, mode, status=0):
        result = self.run_helper("get")
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stdout, f"{mode}\n")
        self.assertEqual(self.sudo_log.read_text(), "")
        return result.stderr

    def test_get_reports_uniform_governors_without_optional_controls(self):
        for mode, governor in [("stable", "performance"), ("burstable", "powersave")]:
            with self.subTest(mode=mode):
                self.write_cpu("cpufreq/policy0/scaling_governor", governor)
                self.write_cpu("cpufreq/policy7/scaling_governor", governor)
                self.assertEqual(self.assert_mode(mode), "")

    def test_get_reports_unknown_when_governors_do_not_identify_a_mode(self):
        self.latency.write_bytes(struct.pack("=i", 1))
        first_governor = self.write_cpu("cpufreq/policy0/scaling_governor", "schedutil")
        self.assert_mode("unknown", status=1)
        first_governor.write_text("performance\n")
        governor_path = self.cpu / "cpufreq/policy7/scaling_governor"
        governor_path.parent.mkdir()
        self.assert_mode("unknown", status=1)
        governor_path.mkdir()
        self.assert_mode("unknown", status=1)
        governor_path.rmdir()
        governor_path.write_text("powersave\n")
        self.assert_mode("unknown", status=1)

    def test_get_reports_unknown_with_only_matching_latency(self):
        for mode, latency in [("stable", 1), ("burstable", 200)]:
            with self.subTest(mode=mode):
                self.latency.write_bytes(struct.pack("=i", latency))
                error = self.assert_mode("unknown", status=1)
                self.assertIn("no cpufreq governor or CPU boost control", error)
                self.assertIn(f"{latency} µs matches {mode} mode", error)
                self.assertIn("WARNING: Latency alone cannot confirm the mode", error)

    def test_get_reports_boost_state_without_governors(self):
        self.write_cpu("intel_pstate/no_turbo", 1)
        self.latency.write_bytes(struct.pack("=i", 1))
        error = self.assert_mode("unknown", status=1)
        self.assertIn("no cpufreq governor", error)
        self.assertNotIn("or CPU boost control", error)
        self.assertRegex(error, r"CPU boost[^\n]*disabled")

    def test_get_reports_unknown_without_governors_or_recognized_latency(self):
        self.assertIn("cpufreq", self.assert_mode("unknown", status=1).lower())

        self.latency.write_bytes(struct.pack("=i", 73))
        self.assertIn("73", self.assert_mode("unknown", status=1))

        self.latency.write_bytes(struct.pack("=i", 1)[:-1])
        error = self.assert_mode("unknown", status=1).lower()
        self.assertIn("latency", error)
        self.assertIn("read", error)

    def test_get_checks_controls_without_changing_the_mode(self):
        for mode, governor, boost_value, latency, other_latency, boost_warning in [
            ("stable", "performance", 0, 1, 200, "CPU boost is enabled, expected disabled."),
            ("burstable", "powersave", 1, 200, 1, "CPU boost is disabled, expected enabled."),
        ]:
            with self.subTest(mode=mode):
                self.write_cpu("cpufreq/policy0/scaling_governor", governor)
                no_turbo = self.write_cpu("intel_pstate/no_turbo", 1 - boost_value)
                self.latency.write_bytes(struct.pack("=i", latency))
                self.assertEqual(self.assert_mode(mode), "")

                no_turbo.write_text(f"{boost_value}\n")
                self.assertIn(boost_warning, self.assert_mode(mode))
                boost = self.write_cpu("cpufreq/boost", boost_value)
                self.assertEqual(self.assert_mode(mode), "")

                boost.write_text(f"{1 - boost_value}\n")
                self.latency.write_bytes(struct.pack("=i", other_latency))
                warnings = self.assert_mode(mode)
                self.assertIn(boost_warning, warnings)
                self.assertIn(
                    f"Effective CPU latency is {other_latency} µs, expected {latency} µs.",
                    warnings,
                )
                self.assertEqual(boost.read_text(), f"{1 - boost_value}\n")
                self.assertEqual(self.latency.read_bytes(), struct.pack("=i", other_latency))
                boost.unlink()

    def test_get_warns_about_invalid_boost_and_truncated_latency(self):
        self.write_cpu("cpufreq/policy0/scaling_governor", "powersave")
        self.write_cpu("cpufreq/boost", "invalid")
        self.latency.write_bytes(struct.pack("=i", 200)[:-1])
        warnings = self.assert_mode("burstable")
        self.assertIn("Failed to read CPU boost", warnings)
        self.assertIn("Failed to read the effective CPU latency", warnings)

    def test_set_applies_governor_latency_and_preferred_boost_control(self):
        self.latency.touch()
        self.write_cpu("cpufreq/policy0/scaling_available_governors", "performance powersave")
        for mode, governor, latency, boost, no_turbo in [
            ("stable", "performance", 1, 0, 1),
            ("burstable", "powersave", 200, 1, 0),
        ]:
            primary = self.write_cpu("cpufreq/boost", 1 - boost)
            fallback = self.write_cpu("intel_pstate/no_turbo", 1 - no_turbo)
            for control, value in [(primary, boost), (fallback, no_turbo)]:
                with self.subTest(mode=mode, boost_control=control.name):
                    self.sudo_log.write_text("")
                    result = self.run_helper("set", mode)
                    control.unlink()
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn(f"{mode} mode requested", result.stderr)
                    self.assertEqual(self.sudo_log.read_text().splitlines(), [
                        f"-n /usr/libexec/tuned/pmqos-static.py cpu_dma_latency={latency}",
                        f"-n /usr/bin/cpupower frequency-set -g {governor}",
                        f"-n /usr/bin/tee {control}",
                        str(value),
                    ])

    def test_invalid_arguments_report_usage_without_requesting_writes(self):
        self.latency.touch()
        self.write_cpu("cpufreq/boost", 0)
        self.write_cpu("cpufreq/policy0/scaling_available_governors", "performance powersave")
        for args in [
            (), ("stable",), ("get", "stable"), ("set",), ("set", "unknown"),
            ("set", "stable", "extra"),
        ]:
            with self.subTest(args=args):
                result = self.run_helper(*args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("usage:", result.stderr.lower())
                self.assertEqual(self.sudo_log.read_text(), "")
