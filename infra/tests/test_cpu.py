import os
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
