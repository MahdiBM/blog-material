import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


HELPER = Path(__file__).resolve().parents[1] / "ansible/roles/install_swift/files/prefetch-swift.sh"
MIB = 1024 * 1024
CHUNK = 4 * MIB
LIMIT = 512 * MIB


class SwiftPrefetchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.toolchain = self.root / "swift toolchain"
        self.scan = self.toolchain / "usr/lib/swift/host/compiler/lib_InternalSwiftScan.so"
        self.frontend = self.toolchain / "usr/bin/swift-frontend"
        for target in (self.scan, self.frontend):
            target.parent.mkdir(parents=True)
        self.set_sizes(1, 1)

        self.meminfo = self.root / "meminfo"
        self.xargs_arguments = self.root / "xargs_arguments"
        self.xargs_input = self.root / "xargs_input"
        commands = {
            "awk": '[[ ${!#} == /proc/meminfo ]]\n'
                   'exec /usr/bin/awk "${@:1:$#-1}" "$MEMINFO"',
            "xargs": 'printf \'%s\\0\' "$@" > "$XARGS_ARGUMENTS"\n'
                     'tee "$XARGS_INPUT" | /usr/bin/xargs "$@"',
            "dd": 'exit "$DD_EXIT"',
        }
        if sys.platform == "darwin":
            commands["stat"] = 'exec /usr/bin/stat -f "%z" -- "${!#}"'
        for name, body in commands.items():
            path = self.root / name
            path.write_text("#!/usr/bin/env bash\nset -Eeuo pipefail\numask 077\n" + body + "\n")
            path.chmod(0o700)

    def set_sizes(self, scan, frontend):
        for path, size in ((self.scan, scan), (self.frontend, frontend)):
            with path.open("wb") as target:
                target.truncate(size)

    def run_helper(self, meminfo="MemAvailable: 2097152 kB\n", dd_exit=0):
        self.meminfo.write_text(meminfo)
        return subprocess.run(
            [HELPER, self.toolchain],
            env={
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "MEMINFO": str(self.meminfo),
                "XARGS_ARGUMENTS": str(self.xargs_arguments),
                "XARGS_INPUT": str(self.xargs_input),
                "DD_EXIT": str(dd_exit),
            },
            capture_output=True, text=True, timeout=10,
        )

    def assert_skipped(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, result.stderr), ("", ""))
        self.assertFalse(self.xargs_arguments.exists())

    def test_interleaves_files_and_reads_from_both_ends(self):
        self.set_sizes(2 * CHUNK + 1, 3 * CHUNK + 1)
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.xargs_arguments.read_bytes().split(b"\0"),
            [b"-0", b"-n", b"3", b"-P", b"8", b"dd", b"bs=256K", b"status=none", b"of=/dev/null", b""],
        )
        chunks = [
            (self.scan, 0), (self.frontend, 0),
            (self.scan, 32), (self.frontend, 48),
            (self.scan, 16), (self.frontend, 16),
            (self.frontend, 32),
        ]
        expected = b"".join(os.fsencode(f"if={path}\0skip={skip}\0count=16\0") for path, skip in chunks)
        self.assertEqual(self.xargs_input.read_bytes(), expected)

    def test_skips_missing_empty_linked_or_nonregular_targets(self):
        self.scan.unlink()
        self.assert_skipped(self.run_helper())
        self.scan.touch()
        self.assert_skipped(self.run_helper())
        self.scan.unlink()
        self.scan.symlink_to(self.frontend)
        self.assert_skipped(self.run_helper())
        self.scan.unlink()
        self.scan.mkdir()
        self.assert_skipped(self.run_helper())

    def test_caps_combined_size_at_512_mib(self):
        self.set_sizes(LIMIT // 2, LIMIT // 2 + 1)
        self.assert_skipped(self.run_helper())
        self.set_sizes(LIMIT // 2, LIMIT // 2)
        result = self.run_helper()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.xargs_input.read_bytes().count(b"count=16\0"), LIMIT // CHUNK)

    def test_requires_at_least_twice_the_target_bytes_in_available_memory(self):
        meminfo = f"MemAvailable: {4 * CHUNK // 1024} kB\n"
        self.set_sizes(CHUNK, CHUNK + 1)
        self.assert_skipped(self.run_helper(meminfo))
        self.set_sizes(CHUNK, CHUNK)
        result = self.run_helper(meminfo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.xargs_input.read_bytes().count(b"count=16\0"), 2)

    def test_skips_missing_or_malformed_available_memory(self):
        for available in ("", "MemAvailable: invalid kB\n"):
            with self.subTest(available=available):
                self.assert_skipped(self.run_helper("MemFree: 2097152 kB\n" + available))

    def test_reports_reader_failure(self):
        result = self.run_helper(dd_exit=1)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.xargs_input.exists())
