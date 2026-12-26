import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

if __package__:
    from .playbooks.filter_plugins.machines import architecture_color
    from .playbooks.filter_plugins.terminal import INLINE_CODE, bench_color, bench_message, bench_palette
else:
    from playbooks.filter_plugins.machines import architecture_color
    from playbooks.filter_plugins.terminal import INLINE_CODE, bench_color, bench_message, bench_palette


PROGRESS_MARKER = b"@@builder-progress@@"
PROGRESS_COMMAND = re.compile(r"`(make [^`\n]+)`")
TERMINAL_LOCK = threading.Lock()
POLL_INTERVAL = 0.05
DRAIN_GRACE = 0.5
SIGNAL_GRACE = ((signal.SIGTERM, 2), (signal.SIGKILL, 1))


def group_running(process):
    process.poll()
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return process.poll() is None
    except PermissionError:
        return True
    return True


def stop_group(process):
    try:
        for sig, grace in SIGNAL_GRACE:
            if not group_running(process):
                return True
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + grace
            while time.monotonic() < deadline and group_running(process):
                time.sleep(POLL_INTERVAL)
        return not group_running(process)
    except OSError:
        return False


class BuilderLog:
    def __init__(self, arch, cancel, *, on_start=None):
        self.arch = arch
        self.cancel = cancel
        self.on_start = on_start
        self.safe_to_clean = True
        self._log_failed = False
        self._terminal_failed = False

    def __enter__(self):
        self._file = tempfile.NamedTemporaryFile(prefix=f"ami-{self.arch}-", suffix=".log", buffering=0, delete=False)
        self.path = Path(self._file.name).absolute()
        return self

    def __exit__(self, *exception):
        try:
            self._file.close()
        except OSError as error:
            self._log_failure(error)

    def _log_failure(self, error):
        if not self._log_failed:
            self._log_failed = True
            self._terminal(f"Could not write to builder log {shlex.quote(str(self.path))}. {error}")

    def _write(self, data):
        if self._log_failed:
            return
        data = re.sub(rb"\033\[[0-9;]*m", b"", data)
        try:
            if self._file.write(data) != len(data):
                raise OSError("The log write was incomplete.")
        except (OSError, ValueError) as error:
            self._log_failure(error)

    def _terminal(self, message, *, record=False):
        label = f"{self.arch:<6}"
        lines = message.splitlines()
        if record:
            self._write("".join(f"  {label}  {line}\n" for line in lines).encode(errors="replace"))
        colored = bench_color(label, architecture_color(self.arch))
        inline_code = PROGRESS_COMMAND if record else INLINE_CODE
        text = "\n".join(f"  {colored}  {bench_message(line, inline_code=inline_code)}" for line in lines)
        with TERMINAL_LOCK:
            if self._terminal_failed:
                return
            try:
                print(text, flush=True)
            except (OSError, ValueError) as error:
                self._terminal_failed = True
                notice = f"Could not display builder progress on stdout. {error}\n"
            else:
                return
        self._write(notice.encode(errors="replace"))

    def progress(self, message):
        self._terminal(message, record=True)

    def _output_line(self, line):
        if line.startswith(PROGRESS_MARKER):
            try:
                notice = json.loads(line[len(PROGRESS_MARKER):])
            except ValueError:
                notice = None
            if isinstance(notice, str):
                self._write(notice.encode(errors="replace") + b"\n")
                self._terminal(notice.strip())
                return
        self._write(line + b"\n")

    def _output_chunk(self, chunk, pending):
        lines = chunk.split(b"\n")
        for line in lines[:-1]:
            if pending is None:
                self._write(line + b"\n")
            else:
                self._output_line(pending + line)
            pending = b""
        line = lines[-1]
        if not line:
            return pending
        if pending is not None:
            line = pending + line
            if PROGRESS_MARKER.startswith(line) or line.startswith(PROGRESS_MARKER):
                return line
        if partial := re.search(rb"\033(?:\[[0-9;]*)?\Z", line):
            self._write(line[:partial.start()])
            return partial[0]
        self._write(line)
        return None

    def _drain(self, process, setup):
        pending = b""
        deadline = None
        with selectors.DefaultSelector() as reader:
            reader.register(process.stdout, selectors.EVENT_READ)
            try:
                while reader.get_map() or process.poll() is None:
                    if setup and self.cancel.is_set():
                        raise KeyboardInterrupt
                    if process.poll() is not None:
                        if deadline is None:
                            deadline = time.monotonic() + DRAIN_GRACE
                        if time.monotonic() >= deadline:
                            return False
                    if reader.select(POLL_INTERVAL):
                        chunk = os.read(process.stdout.fileno(), 8192)
                        if chunk:
                            pending = self._output_chunk(chunk, pending)
                        else:
                            reader.unregister(process.stdout)
                return True
            finally:
                if pending:
                    self._output_line(pending)
                elif pending is None:
                    self._write(b"\n")

    def _failure(self, message, start):
        diagnostics = ""
        if start is not None:
            try:
                end = self._file.tell()
                start = max(start, end - 8192)
                tail = os.pread(self._file.fileno(), end - start, start).decode(errors="replace")
                failures = re.findall(r"^  (✗ .*(?:\n+    .*)*)", tail, re.MULTILINE)
                if failures:
                    tail = "\n".join(failures)
                diagnostics = "\n".join(tail.strip().splitlines()[-20:])
            except (OSError, ValueError):
                pass
        stopped = "" if self.safe_to_clean else "\nCould not verify that the command group stopped."
        details = f"\n{diagnostics}" if diagnostics else ""
        self._terminal(f"{message}{details}{stopped}\nFull log at {shlex.quote(str(self.path))}", record=self._terminal_failed)

    def run(self, command, *, env, step, cwd=None, setup=False):
        if not self.safe_to_clean:
            raise OSError("A previous builder command may still be running.")
        self._write(f"\n{step}\n".encode())
        start = None
        if not self._log_failed:
            try:
                start = self._file.tell()
            except (OSError, ValueError) as error:
                self._log_failure(error)
        try:
            if setup and self.cancel.is_set():
                raise KeyboardInterrupt
            child_env = dict(env, PYTHONUNBUFFERED="1", BENCH_BUILDER_PROGRESS=PROGRESS_MARKER.decode(),
                             ANSIBLE_FORCE_COLOR="1" if bench_palette(None) else "0", ANSIBLE_DEBUG="0", TF_LOG="OFF")
            launch = command if self.on_start is None else ["/bin/sh", "-c", 'read -r ready && exec "$@"', "builder", *command]
            process = subprocess.Popen(
                launch, cwd=cwd, env=child_env, stdin=subprocess.DEVNULL if self.on_start is None else subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True,
            )
            self.safe_to_clean = False
            with process.stdout:
                try:
                    if self.on_start is not None:
                        with process.stdin:
                            self.on_start(process.pid)
                            if setup and self.cancel.is_set():
                                raise KeyboardInterrupt
                            process.stdin.write(b"\n")
                    drained = self._drain(process, setup)
                    self.safe_to_clean = drained and not group_running(process)
                    if process.returncode:
                        raise subprocess.CalledProcessError(process.returncode, command)
                    if not self.safe_to_clean:
                        raise OSError("A child process was still running after the command exited.")
                    if setup and self.cancel.is_set():
                        raise KeyboardInterrupt
                finally:
                    if not self.safe_to_clean and stop_group(process):
                        self.safe_to_clean = self._drain(process, setup=False)
        except subprocess.CalledProcessError as error:
            self._failure(f"{step} failed (exit {error.returncode}).", start)
            raise
        except OSError as error:
            self._failure(f"{step} failed. {error.strerror or error}", start)
            raise
        except KeyboardInterrupt:
            self._failure(f"{step} interrupted.", start)
            raise
