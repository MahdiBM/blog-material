import errno
import io
import os
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from infra.ansible.builder import BuilderLog, PROGRESS_MARKER
from infra.ansible.playbooks.filter_plugins import terminal


class BuilderLogTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="builder logs ")))
        self.enterContext(patch.object(tempfile, "tempdir", str(self.root)))
        self.enterContext(patch.object(terminal, "PALETTE", {}))
        self.terminal = self.enterContext(redirect_stdout(io.StringIO()))
        self.cancel = threading.Event()

    def wait_until(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Builder did not reach the expected state.")
            time.sleep(0.02)

    def test_private_independent_logs_stream_partial_output_and_forward_only_marked_notices(self):
        program = """
import json, os, sys, time
from pathlib import Path

print('partial stdout', end='')
print(' and stderr', end='', file=sys.stderr)
gate = Path(sys.argv[1])
for _ in range(250):
    if gate.exists():
        break
    time.sleep(0.02)
else:
    sys.exit(1)
print('')
marker = os.environ['BENCH_BUILDER_PROGRESS']
notice = json.dumps('Billing started.\\nLogin warning.')
print(marker[:4], end='')
time.sleep(0.1)
print(marker[4:] + notice)
"""
        gate = self.root / "continue"
        with BuilderLog("x86_64", self.cancel) as x86, BuilderLog("arm64", self.cancel) as arm:
            with ThreadPoolExecutor(max_workers=2) as workers:
                runs = [workers.submit(log.run, [sys.executable, "-c", program, str(gate)], env=os.environ,
                                       step="Setup", setup=True) for log in (x86, arm)]
                try:
                    self.wait_until(lambda: all(b"partial stdout and stderr" in log.path.read_bytes() for log in (x86, arm)))
                    self.assertEqual(self.terminal.getvalue(), "")
                finally:
                    gate.touch()
                for run in runs:
                    run.result(timeout=5)
            arm.progress("Preparing the AMI…")
        self.assertNotEqual(x86.path, arm.path)
        for log in (x86, arm):
            self.assertTrue(log.path.is_absolute())
            self.assertEqual(stat.S_IMODE(log.path.stat().st_mode), 0o600)
            output = log.path.read_bytes()
            self.assertIn(b"Billing started.\nLogin warning.\n", output)
            self.assertNotIn(PROGRESS_MARKER, output)
            self.assertIn(f"  {log.arch:<6}  Billing started.\n  {log.arch:<6}  Login warning.", self.terminal.getvalue())
        self.assertNotIn("Preparing the AMI", x86.path.read_text())
        self.assertIn("  arm64   Preparing the AMI…", arm.path.read_text())

    @patch.dict("os.environ", TERM="xterm-256color", NO_COLOR="", COLORTERM="truecolor", COLORFGBG="15;0",
                ANSIBLE_FORCE_COLOR="0", ANSIBLE_NOCOLOR="0")
    def test_progress_and_billing_keep_terminal_colors_and_plain_logs(self):
        program = """
from infra.ansible.playbooks.filter_plugins.terminal import bench_color, bench_live_message, bench_message

started = bench_color('12:00 UTC', 'value')
billing = bench_color("You're now being billed for it.", 'warning')
print(bench_live_message(f'── {started} ── The instance is up. {billing} ──'))
print(bench_live_message(bench_message("Run `make aws ARGS='login'`, then `make status`.")))
print(bench_color('Setup details.', 'value'))
"""
        os.environ.pop("MACHINES_COLOR", None)
        for arch, color, enabled in (("x86_64", "purple", True), ("arm64", "cyan", True), ("arm64", "cyan", False)):
            with (
                self.subTest(arch=arch, enabled=enabled),
                patch.object(terminal, "PALETTE", terminal.bench_palette(enabled, "dark")),
                BuilderLog(arch, self.cancel) as log,
                redirect_stdout(io.StringIO()) as output,
            ):
                progress = terminal.bench_color("Setting up Swift…", "progress")
                log.progress(progress)
                log.run([sys.executable, "-B", "-c", program], env=os.environ, cwd=Path(__file__).resolve().parents[2],
                        step="Setup", setup=True)
                log.progress("Cleaning up temporary builder `example`…")
                label = terminal.bench_color(f"{arch:<6}", color)
                started = terminal.bench_color("12:00 UTC", "value")
                billing = terminal.bench_color("You're now being billed for it.", "warning")
                login = terminal.bench_color("make aws ARGS='login'", "command") if enabled else "`make aws ARGS='login'`"
                status = terminal.bench_color("make status", "command") if enabled else "`make status`"
                self.assertEqual(output.getvalue().splitlines(), [
                    f"  {label}  {progress}",
                    f"  {label}  ── {started} ── The instance is up. {billing} ──",
                    f"  {label}  Run {login}, then {status}.",
                    f"  {label}  Cleaning up temporary builder `example`…",
                ])
                self.assertEqual(
                    log.path.read_text(),
                    f"  {arch:<6}  Setting up Swift…\n\nSetup\n"
                    "── 12:00 UTC ── The instance is up. You're now being billed for it. ──\n"
                    "Run `make aws ARGS='login'`, then `make status`.\nSetup details.\n"
                    f"  {arch:<6}  Cleaning up temporary builder `example`…\n",
                )

    def test_log_stays_plain_when_a_color_sequence_spans_reads(self):
        line = b"  \033[1;38;2;74;217;104mCreating\033[0m the instance\n"
        with BuilderLog("arm64", self.cancel) as log:
            pending = b""
            for byte in line:
                pending = log._output_chunk(bytes([byte]), pending)
        self.assertEqual(log.path.read_bytes(), b"  Creating the instance\n")

    def test_failures_show_only_the_current_step_and_keep_original_error(self):
        secret = "unused-command-argument"
        failure = [sys.executable, "-c", "import sys; sys.exit('destroy failure')", secret]
        with BuilderLog("arm64", self.cancel) as log:
            log.run([sys.executable, "-c", "print('setup details')"], env=os.environ, step="Setup", setup=True)
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                log.run(failure, env=os.environ, step="Cleanup")
            self.assertTrue(log.safe_to_clean)
        self.assertEqual(caught.exception.cmd, failure)
        self.assertEqual(caught.exception.returncode, 1)
        output = self.terminal.getvalue()
        self.assertIn("Cleanup failed (exit 1).", output)
        self.assertIn("destroy failure", output)
        self.assertIn(shlex.quote(str(log.path)), output)
        self.assertNotIn(secret, output + log.path.read_text())
        self.assertNotIn("setup details", output)
        self.assertIn("setup details", log.path.read_text())

    def test_profile_tasks_recap_does_not_hide_the_setup_error(self):
        task = "prepare_machine : provision | Disable background services and timers that affect benchmarks"
        timeout = "Task failed: Timeout (12s) waiting for privilege escalation prompt:"
        timestamp = "Thursday 24 December 2026  15:56:25 +0330 (0:00:00.008)       0:03:31.749 *****"
        recap = "TASKS RECAP ********************************************************************"
        timing = "launch-machine | Apply the session stack ------------------------------- 33.35s"
        transcript = (
            f"  ✗ {task}\n    {timeout}\n" * 2
            + f"  ✗ {task}\n    All items completed\n    `make status` shows whether the instance still runs.\n"
            + f"{timestamp}\n" * 8
            + f"\n{recap}\n{timestamp}\n{'=' * 79}\n{task} - 107.33s\n"
            + f"{timing}\n" * 21
        )
        failure = [sys.executable, "-c", "import sys; sys.stdout.write(sys.argv[1]); sys.exit(4)", transcript]
        with BuilderLog("arm64", self.cancel) as log:
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                log.run(failure, env=os.environ, step="Setup", setup=True)
            self.assertTrue(log.safe_to_clean)
        self.assertEqual(caught.exception.cmd, failure)
        self.assertEqual(caught.exception.returncode, 4)
        output = self.terminal.getvalue()
        self.assertIn("Setup failed (exit 4).", output)
        self.assertIn(f"✗ {task}", output)
        self.assertIn(timeout, output)
        self.assertIn(f"Full log at {shlex.quote(str(log.path))}", output)
        self.assertNotIn(timestamp, output)
        self.assertNotIn(recap, output)
        self.assertNotIn(timing, output)
        self.assertEqual(log.path.read_text(), f"\nSetup\n{transcript}")

    def test_broken_stdout_keeps_draining_setup_and_cleanup_to_the_log(self):
        class BrokenTerminal(io.StringIO):
            def write(self, text):
                raise BrokenPipeError(errno.EPIPE, "Broken pipe")

        setup = "import os; print(os.environ['BENCH_BUILDER_PROGRESS'] + '\"Billing started.\"'); print('setup complete')"
        with BuilderLog("arm64", self.cancel) as log, redirect_stdout(BrokenTerminal()):
            log.run([sys.executable, "-c", setup], env=os.environ, step="Setup", setup=True)
            log.progress("Cleaning up the builder…")
            log.run([sys.executable, "-c", "print('cleanup complete')"], env=os.environ, step="Cleanup")
        output = log.path.read_text()
        self.assertIn("Billing started.", output)
        self.assertIn("Could not display builder progress on stdout", output)
        self.assertIn("setup complete", output)
        self.assertIn("Cleaning up the builder…", output)
        self.assertIn("cleanup complete", output)
        self.assertTrue(log.safe_to_clean)

    def test_log_write_failure_keeps_terminal_notices_and_allows_cleanup(self):
        cleanup = self.root / "cleaned"
        setup = "import os, sys; print(os.environ['BENCH_BUILDER_PROGRESS'] + '\"Billing started.\"'); sys.exit(47)"
        with (BuilderLog("arm64", self.cancel) as log,
              patch.object(log._file, "write", side_effect=OSError(errno.ENOSPC, "No space left on device"))):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                log.run([sys.executable, "-c", setup], env=os.environ, step="Setup", setup=True)
            self.assertEqual(caught.exception.returncode, 47)
            log.progress("Cleaning up the builder…")
            log.run([sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()", str(cleanup)],
                    env=os.environ, step="Cleanup")
        self.assertTrue(cleanup.exists())
        output = self.terminal.getvalue()
        self.assertIn("Could not write to builder log", output)
        self.assertIn("Billing started.", output)
        self.assertIn("Setup failed (exit 47).", output)
        self.assertIn("Cleaning up the builder…", output)

    def test_start_callback_runs_before_the_command_and_leaves_its_stdin_at_eof(self):
        marker = self.root / "started"
        command = [sys.executable, "-c", """
import os, sys
from pathlib import Path
assert sys.stdin.read() == ''
Path(sys.argv[1]).write_text(str(os.getpid()))
""", str(marker)]
        pids = []

        def register(pid):
            self.assertFalse(marker.exists())
            pids.append(pid)

        with BuilderLog("arm64", self.cancel, on_start=register) as log:
            log.run(command, env=os.environ, step="Setup", setup=True)
        self.assertEqual(pids, [int(marker.read_text())])

    def test_start_callback_failure_stops_the_group_without_launching_the_command(self):
        marker = self.root / "started"
        command = [sys.executable, "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()", str(marker)]
        pids = []

        def register(pid):
            pids.append(pid)
            raise OSError("Cannot register builder command.")

        with BuilderLog("arm64", self.cancel, on_start=register) as log:
            with self.assertRaisesRegex(OSError, "Cannot register builder command"):
                log.run(command, env=os.environ, step="Setup", setup=True)
        self.assertFalse(marker.exists())
        self.assertTrue(log.safe_to_clean)
        with self.assertRaises(ProcessLookupError):
            os.killpg(pids[0], 0)

    def test_cancel_stops_the_setup_group_and_keeps_cleanup_running(self):
        program = """
import os, signal, subprocess, sys, time
from pathlib import Path

child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'])
def stop(signum, frame):
    child.wait(timeout=3)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
Path(sys.argv[1]).write_text(str(os.getpgrp()))
child.wait(timeout=15)
"""
        ready = self.root / "ready"
        with BuilderLog("x86_64", self.cancel) as log:
            with ThreadPoolExecutor() as workers:
                run = workers.submit(log.run, [sys.executable, "-c", program, str(ready)],
                                     env=os.environ, step="Setup", setup=True)
                try:
                    self.wait_until(lambda: ready.exists() and ready.stat().st_size > 0)
                    group = int(ready.read_text())
                    self.assertNotEqual(group, os.getpgrp())
                finally:
                    self.cancel.set()
                with self.assertRaises(KeyboardInterrupt):
                    run.result(timeout=5)
            with self.assertRaises(ProcessLookupError):
                os.killpg(group, 0)
            self.assertTrue(log.safe_to_clean)
            log.run([sys.executable, "-c", "print('Cleanup completed.')"], env=os.environ, step="Cleanup")
        self.assertIn("Setup interrupted.", self.terminal.getvalue())
        self.assertIn("Cleanup completed.", log.path.read_text())

    def test_cancel_blocks_cleanup_if_a_detached_child_still_has_the_output_pipe(self):
        child = """
import sys, time
from pathlib import Path

root = Path(sys.argv[1])
(root / 'ready').touch()
for _ in range(250):
    if (root / 'release').exists():
        break
    time.sleep(0.02)
(root / 'done').touch()
"""
        parent = """
import subprocess, sys

subprocess.run([sys.executable, '-c', *sys.argv[1:]], start_new_session=True)
"""
        with (BuilderLog("arm64", self.cancel) as log,
              patch("infra.ansible.builder.DRAIN_GRACE", 0.1),
              ThreadPoolExecutor() as workers):
            run = workers.submit(log.run, [sys.executable, "-c", parent, child, str(self.root)],
                                 env=os.environ, step="Setup", setup=True)
            try:
                self.wait_until((self.root / "ready").exists)
                self.cancel.set()
                with self.assertRaises(KeyboardInterrupt):
                    run.result(timeout=4)
                self.assertFalse(log.safe_to_clean)
            finally:
                (self.root / "release").touch()
                self.wait_until((self.root / "done").exists)

    def test_cancel_escalates_to_kill_if_setup_ignores_termination(self):
        program = "import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(os.getpgrp()); time.sleep(15)"
        with (BuilderLog("x86_64", self.cancel) as log,
              patch("infra.ansible.builder.SIGNAL_GRACE", ((signal.SIGTERM, 0.1), (signal.SIGKILL, 1))),
              ThreadPoolExecutor() as workers):
            run = workers.submit(log.run, [sys.executable, "-c", program], env=os.environ, step="Setup", setup=True)
            try:
                self.wait_until(lambda: log.path.read_bytes().strip().rsplit(b"\n", 1)[-1].isdigit())
                group = int(log.path.read_bytes().splitlines()[-1])
            finally:
                self.cancel.set()
            with self.assertRaises(KeyboardInterrupt):
                run.result(timeout=5)
            with self.assertRaises(ProcessLookupError):
                os.killpg(group, 0)
            self.assertTrue(log.safe_to_clean)

    def test_unverified_child_group_blocks_followup_cleanup(self):
        with (BuilderLog("arm64", self.cancel) as log,
              patch("infra.ansible.builder.group_running", return_value=True),
              patch("infra.ansible.builder.stop_group", return_value=False)):
            with self.assertRaisesRegex(OSError, "child process was still running"):
                log.run([sys.executable, "-c", "pass"], env=os.environ, step="Setup", setup=True)
            self.assertFalse(log.safe_to_clean)
            with self.assertRaisesRegex(OSError, "previous builder command may still be running"):
                log.run([sys.executable, "-c", "pass"], env=os.environ, step="Cleanup")
        self.assertIn("Could not verify that the command group stopped.", self.terminal.getvalue())
