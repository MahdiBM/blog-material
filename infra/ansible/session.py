import fcntl
import json
import os
import shlex
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

if __package__:
    from .options import parse_options, resume_arguments, stderr_text, valid_session_name
else:
    from options import parse_options, resume_arguments, stderr_text, valid_session_name


INFRA = Path(__file__).resolve().parent.parent
TERRAFORM = INFRA / "terraform"
SESSIONS = INFRA / ".sessions"
WORKSPACES = TERRAFORM / "terraform.tfstate.d"
LOCKS = SESSIONS / ".locks"
SHARED_PLAYBOOKS = {"prepare-for-bootstrap", "check-quota", "list-machine-prices", "check-bootstrap", "overview"}
ANSIBLE_PREVIEW = {"-h", "--help", "--version", "--list-hosts", "--list-tags", "--list-tasks", "--syntax-check", "-C", "--check"}


class SessionError(Exception):
    pass


def report(message, *, warning=False):
    prefix = stderr_text("Warning:", "yellow") if warning else stderr_text("✗", "red")
    print(f"{prefix} {stderr_text(message)}", file=sys.stderr)


def directory(name):
    return INFRA / ".session" if name == "default" else SESSIONS / name


def state_file(name):
    return (TERRAFORM if name == "default" else WORKSPACES / name) / "terraform.tfstate"


def legacy_root_volume_size(resources, instance_id):
    for resource in resources:
        if resource["mode"] != "managed" or resource.get("module"):
            continue
        if resource.get("type") != "aws_instance" or resource.get("name") != "bench":
            continue
        for instance in resource["instances"]:
            attributes = instance.get("attributes") or {}
            if instance.get("deposed") or attributes.get("id") != instance_id:
                continue
            devices = attributes.get("root_block_device") or []
            if len(devices) == 1:
                return devices[0].get("volume_size")


def session_record(name):
    state = state_file(name)
    folder = directory(name)
    if any(path.is_symlink() for path in (SESSIONS, WORKSPACES, folder, state.parent, state)):
        raise SessionError(f"Cannot verify session `{name}`. Its directory or state is a symbolic link.")
    if not state.exists():
        return {} if folder.exists() else None
    try:
        data = json.loads(state.read_bytes())
        if data["version"] != 4:
            raise ValueError
        if not any(resource["mode"] == "managed" and resource["instances"] for resource in data["resources"]):
            return {} if folder.exists() else None
        outputs = data["outputs"]
        record = {
            key: outputs[key]["value"]
            for key in ("session_name", "account_id", "region", "instance_id", "instance_type", "market",
                        "availability_zone", "deadline_unix", "hourly_price_usd", "root_volume_size_gib", "additional_prices")
            if key in outputs
        }
        if "root_volume_size_gib" not in record and record.get("instance_id"):
            size = legacy_root_volume_size(data["resources"], record["instance_id"])
            if size:
                record["root_volume_size_gib"] = size
    except (KeyError, ValueError, TypeError, AttributeError, OSError) as error:
        raise SessionError(f"Cannot read the Terraform state for `{name}` at {state}. Restore it before continuing.") from error
    if record.get("session_name", "default" if "instance_id" in record else name) != name:
        raise SessionError(f"The Terraform state in `{name}` belongs to another session. Check {state}.")
    return record


@contextmanager
def lock(key, *, shared=False, wait=False):
    if SESSIONS.is_symlink() or LOCKS.is_symlink():
        raise SessionError("Cannot lock sessions through a symbolic link.")
    SESSIONS.mkdir(mode=0o700, exist_ok=True)
    LOCKS.mkdir(mode=0o700, exist_ok=True)
    with (LOCKS / key).open("a") as handle:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(handle, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            if key.startswith("session-"):
                raise SessionError(
                    f"Session `{key.removeprefix('session-')}` is busy. `make status` shows all sessions."
                ) from error
            raise SessionError("Another operation is using the project. Retry when it finishes.") from error
        yield


def candidate_names():
    names = {"default"}
    for root in (SESSIONS, WORKSPACES):
        if root.is_symlink():
            raise SessionError(f"Cannot verify sessions through a symbolic link at {root}.")
        if root.exists():
            for entry in root.iterdir():
                if entry == LOCKS or not entry.is_dir():
                    continue
                if not valid_session_name(entry.name, existing=True) or entry.name == "default":
                    raise SessionError(f"Unexpected session directory at {entry}. Check its name before continuing.")
                names.add(entry.name)
    return sorted(names)


def session_names():
    return [name for name in candidate_names() if session_record(name) is not None]


def overview_records():
    records = {}
    for name in candidate_names():
        try:
            record = session_record(name)
        except SessionError:
            record = {"invalid": True}
        if record is not None:
            records[name] = record
    for path in LOCKS.glob("session-*"):
        name = path.name.removeprefix("session-")
        if valid_session_name(name, existing=True):
            try:
                with lock(path.name, shared=True):
                    pass
            except SessionError:
                records.setdefault(name, {})["busy"] = True
    return {name: records[name] for name in sorted(records)}


def bootstrap_issue():
    folder = TERRAFORM / "bootstrap"
    try:
        expected = (folder / "policy-id.txt").read_text().strip()
        if not expected:
            raise ValueError
    except (OSError, ValueError):
        return "Cannot read the required bootstrap version. Restore `infra/terraform/bootstrap/policy-id.txt`."

    state = folder / "terraform.tfstate"
    try:
        data = json.loads(state.read_bytes())
        if data["version"] != 4:
            raise ValueError
        for resource in data["resources"]:
            if resource.get("module") or resource["mode"] != "managed":
                continue
            if resource["type"] != "aws_sns_topic_policy" or resource["name"] != "alerts":
                continue
            for instance in resource["instances"]:
                if instance.get("deposed") or instance.get("status") == "tainted":
                    continue
                policy = json.loads(instance["attributes"]["policy"])
                if policy.get("Id") == expected:
                    return None
                if policy.get("Id"):
                    return (
                        "The saved bootstrap version differs from this checkout. "
                        "If the checkout is up to date, run `make bootstrap` before `make up` or `make extend`."
                    )
    except FileNotFoundError:
        return (
            "No bootstrap state in this checkout. If this account was already bootstrapped, restore `infra/terraform/bootstrap/terraform.tfstate`. "
            "Otherwise run `make bootstrap` before `make up` or `make extend`."
        )
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        return f"Cannot verify the bootstrap version. Check the Terraform state at {state}."
    return "Bootstrap is incomplete or outdated. Run `make bootstrap` first."


def check_bootstrap(target):
    issue = bootstrap_issue()
    if issue:
        if target in ("up", "extend"):
            raise SessionError(issue)
        report(issue, warning=True)


def check_selection(target, options, arguments=()):
    name = options["session_name"]
    record = session_record(name)
    if target == "up" and "type" in options:
        if record is not None:
            resume = ""
            if record.get("instance_id"):
                command = shlex.join(resume_arguments(arguments)).replace("$", "$$")
                resume = f"\nIf the instance is running, omit `--type` to resume setup.\n  `make up ARGS={shlex.quote(command)}`"
            raise SessionError(
                f"Session `{name}` already exists.\n"
                f"Providing `--type` (`-t`) requests a new instance.{resume}\n"
                "To launch another instance, choose a different `--name`.\n"
                "`make status` shows all sessions."
            )
        if name == "default":
            raise SessionError("The name `default` is reserved for existing installations. Choose another `--name`.")
    elif record is None:
        reason = ""
        if target == "up":
            reason = (
                "Without `--type` (`-t`), `make up` only resumes an existing session.\n"
                "To launch a new instance, add `--type` and an instance type from `make list-machines`.\n"
            )
        raise SessionError(f"Session `{name}` doesn't exist in this checkout.\n{reason}`make status` shows all sessions.")
    elif target in ("up", "sync", "extend", "ssh") and not record.get("instance_id"):
        raise SessionError(
            f"Session `{name}` is incomplete. Check `make status`. "
            f"To clean it up, run `make down ARGS='--name {name}'`."
        )

    check_bootstrap(target)
    return record


def prepare(*targets):
    with lock("dependencies", wait=True):
        subprocess.run(
            [os.environ.get("BENCH_MAKE", "make"), "--no-print-directory", "-s", *targets, "ARGS="],
            cwd=INFRA.parent, check=True,
        )


def playbook(target, arguments, name=None, **variables):
    play = "machines" if target == "list-machine-prices" else target
    command = ["uv", "run", "--locked", "--no-sync", "ansible-playbook"]
    if target in SHARED_PLAYBOOKS:
        command.extend(["-i", "inventory/benchmark.yml"])
    command.extend([f"playbooks/{play}.yml", *arguments])
    if variables:
        command.extend(["-e", json.dumps(variables)])
    env = dict(os.environ, TF_WORKSPACE=name or "default", BENCH_SESSION_NAME=name or "")
    subprocess.run(command, env=env, check=True)


def bootstrap(target, arguments):
    if target == "unbootstrap" and session_names():
        raise SessionError("Sessions remain in this checkout. `make status` shows which sessions still need cleanup.")
    folder = TERRAFORM / "bootstrap"
    if not (folder / "terraform.tfvars.json").is_file():
        raise SessionError("Copy `infra/terraform/bootstrap/terraform.tfvars.example.json` to `terraform.tfvars.json` in the same directory and fill it in first.")
    prepare("plugin-cache", "ansible-dependencies")
    playbook("check-bootstrap", [], bootstrap_action=target)
    subprocess.run(["terraform", "init", "-input=false", "-lockfile=readonly"], cwd=folder, check=True)
    action = "destroy" if target == "unbootstrap" else "apply"
    subprocess.run(["terraform", action, *arguments], cwd=folder, check=True)


def down(name, arguments):
    playbook("down", arguments, name, bench_preflight_only=False)
    if ANSIBLE_PREVIEW.isdisjoint(arguments) and session_record(name) is not None:
        raise SessionError(
            f"Cleanup of `{name}` could not be verified. The instance may still be running. "
            f"Check `make status ARGS='--name {name}'`."
        )


def confirm_down_all(names):
    if not sys.stdin.isatty():
        raise SessionError(
            "No terminal to confirm cleanup. Run `make down ARGS='--name <name>'` for one session "
            "or `make down ARGS='--all-sessions'` for all sessions."
        )
    sessions = "\n".join(f"  {stderr_text(name, 'blue')}" for name in names)
    prompt = (
        "Machines selected for cleanup\n"
        f"{sessions}\n\n"
        "To remove one machine, press Ctrl+C and run `make down ARGS='--name <name>'`.\n"
        "Press Enter to remove all listed machines."
    )
    print(stderr_text(prompt), file=sys.stderr, flush=True)
    if sys.stdin.readline() != "\n":
        raise SessionError("Stopped, nothing was removed.")


def down_all(names, arguments):
    prepare("ansible-dependencies", "session-init")
    playbook("check-bootstrap", [], bootstrap_action="check-sessions", bench_known_session_names=names)
    if not names:
        print("No sessions remain. No cleanup needed.")
        return
    for name in names:
        print(f"Checking session `{name}` before cleanup…", flush=True)
        playbook("down", [], name, bench_preflight_only=True)
    completed = []
    for name in names:
        if ANSIBLE_PREVIEW.isdisjoint(arguments):
            print(f"Removing session `{name}`…", flush=True)
        try:
            down(name, arguments)
        except (subprocess.CalledProcessError, SessionError, KeyboardInterrupt) as error:
            remaining = names[len(completed):]
            raise SessionError(
                f"Cleanup stopped at `{name}`. Check `make status`.\n"
                f"Completed: {', '.join(completed) or 'none'}\n"
                f"Still to verify: {', '.join(remaining)}"
            ) from error
        completed.append(name)
    if ANSIBLE_PREVIEW.isdisjoint(arguments):
        print(f"Removed all sessions: {', '.join(completed)}.")


def connect(options, ssh_options, remote):
    name = options["session_name"]
    check_selection("ssh", options)
    config = directory(name) / "ssh_config"
    if not config.is_file():
        raise SessionError(f"Missing SSH configuration for `{name}`. Check `make status ARGS='--name {name}'`.")
    result = subprocess.run(["ssh", "-F", config, *ssh_options, "--", "bench", *remote])
    if result.returncode == 255:
        report(
            f"Check `make status ARGS='--name {name}'`. "
            f"If the local IP changed, run `make up ARGS='--name {name} --ssh-ip self-ip'`."
        )
    print(stderr_text(f"If you're done, run `make down ARGS='--name {name}'` to clean up."), file=sys.stderr)
    return result.returncode


def run(target, arguments):
    os.environ["TF_WORKSPACE"] = "default"
    os.environ["BENCH_MAKE_ARGS"] = json.dumps(arguments)
    if target == "ssh":
        return connect(*parse_options(target, arguments))
    options, native = parse_options(target, arguments)
    if target in ("bootstrap", "unbootstrap"):
        with lock("project"):
            bootstrap(target, native)
        return
    if target in SHARED_PLAYBOOKS:
        prepare("ansible-dependencies")
        playbook(target, native)
        return
    if target == "down" and "session_name" not in options:
        with lock("project"):
            names = session_names()
            if names and not options.get("all_sessions"):
                confirm_down_all(names)
            check_bootstrap(target)
            down_all(names, native)
        return
    if target == "status" and "session_name" not in options:
        check_bootstrap(target)
        records = overview_records()
        prepare("ansible-dependencies")
        playbook("overview", native, bench_known_sessions=records)
        return
    name = options["session_name"]
    with lock("project", shared=True), lock(f"session-{name}"):
        record = check_selection(target, options, arguments)
        prepare("ansible-dependencies", "session-init")
        if target == "down":
            return down(name, native)
        extra = {"bench_options": options}
        if target in ("up", "extend", "status") and record and "root_volume_size_gib" in record:
            extra["bench_recorded_volume_size_gib"] = record["root_volume_size_gib"]
        if target == "up":
            extra["interactive"] = sys.stdin.isatty()
        if target in ("up", "sync"):
            with tempfile.TemporaryDirectory(prefix="benchmark-snapshot-") as workspace:
                return playbook(target, native, name, bench_sync_workspace=workspace, **extra)
        playbook(target, native, name, **extra)


if __name__ == "__main__":
    try:
        sys.exit(run(sys.argv[1], sys.argv[2:]))
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (SessionError, OSError) as error:
        report(str(error))
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
