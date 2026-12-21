import fcntl
import json
import os
import re
import secrets
import shlex
import socket
import stat
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal

if __package__:
    from .options import stderr_text
    from .playbooks.filter_plugins.machines import additional_prices, architecture_color, bench_usd, hourly_price, positive_price
    from .playbooks.filter_plugins.session_ownership import builder_workspace_arch, builder_workspace_id
    from .playbooks.filter_plugins.terminal import bench_color, bench_heading, bench_message, bench_ssh_ranges
else:
    from options import stderr_text
    from playbooks.filter_plugins.machines import additional_prices, architecture_color, bench_usd, hourly_price, positive_price
    from playbooks.filter_plugins.session_ownership import builder_workspace_arch, builder_workspace_id
    from playbooks.filter_plugins.terminal import bench_color, bench_heading, bench_message, bench_ssh_ranges


ESTIMATED_RUN_MINUTES = 5
ESTIMATED_STOPPED_MINUTES = 13
ESTIMATED_SNAPSHOT_GIB = 11
OPERATION_NAME = "operation.json"
OPERATION_CONTEXT = ("account", "region", "profile", "owner", "pid")


class MaintenanceError(Exception):
    pass


def terraform_options(target, args):
    operation = "apply" if target == "bootstrap" else "destroy"
    inherited = [shlex.split(os.getenv(key, "")) for key in ("TF_CLI_ARGS", f"TF_CLI_ARGS_{operation}")]
    boolean = {"auto-approve", "input", "no-color", "compact-warnings", "lock", "json", "refresh"}
    valued = {"lock-timeout", "parallelism", "var-file", "var"}
    reconcile = True
    automatic = False
    for source in [*inherited, args]:
        flags = iter(source)
        for arg in flags:
            if arg == "--":
                if next(flags, None) is not None:
                    reconcile = False
                break
            flag, equals, value = arg.lstrip("-").partition("=")
            if not arg.startswith("-"):
                reconcile = False
            elif flag == "destroy" and target == "bootstrap":
                raise MaintenanceError("Run `make unbootstrap` to remove the AMIs and shared resources.")
            elif flag in valued:
                if not equals and next(flags, None) is None:
                    reconcile = False
            elif flag not in boolean:
                reconcile = False
            elif flag == "auto-approve" and source is args:
                automatic = not equals or value == "true"
    return reconcile, automatic


def confirm(prompt, answer=""):
    if not sys.stdin.isatty():
        if answer:
            raise MaintenanceError(
                "Recovering an interrupted build requires an interactive terminal, even with -auto-approve. "
                "Rerun the command there to confirm recovery."
            )
        raise MaintenanceError("Rerun this command in an interactive terminal to approve the AMI changes.")
    print(stderr_text(prompt, "yellow"), file=sys.stderr, flush=True)
    if sys.stdin.readline() != answer + "\n":
        raise MaintenanceError("AMI changes cancelled.")


def preview(context, plan, rates, ssh_ip, *, after_build=False):
    actions = plan["build"]
    labels = {arch: bench_color(arch, architecture_color(arch)) for arch in plan["sources"] | plan["active"]}
    lines = [bench_heading(f"BENCHMARK AMIs · {context['account']} · {context['region']}")]
    for reason in plan["reasons"]:
        arch, separator, detail = reason.partition(" · ")
        lines.append(f"  {labels.get(arch, arch)}{separator}{detail}")
    for arch, image_id in plan["active"].items():
        if arch in actions:
            action = bench_color("replace", "warning")
        elif plan["sources"]:
            action = bench_color("keep", "success")
        else:
            action = bench_color("remove", "error")
        lines.append(f"  {labels[arch]} · {bench_color(image_id, 'value')} · {action}")
    if plan["delete"]:
        images = ", ".join(bench_color(image_id, "value") for image_id in plan["delete"])
        lines.append(f"  {bench_color('Remove', 'error')} {images} and the associated project snapshots.")
    if plan["snapshots"]:
        snapshots = ", ".join(bench_color(snapshot, "value") for snapshot in plan["snapshots"])
        lines.append(f"  Current root snapshots · {snapshots}")
    size = plan["root_volume_size_gib"]
    volume = bench_color(f"{size} GiB", "value")
    if actions:
        disk, ip = additional_prices({"root_volume_size_gib": size, "additional_prices": rates}, datetime.now(UTC))
        if not disk or not ip:
            raise MaintenanceError("Cannot estimate builder costs without prices for the root disk and public IPv4 address.")
        total = Decimal(0)
        for arch in actions:
            builder = rates["builders"][arch]
            hourly = Decimal(builder["hourly_price_usd"]) + disk + ip
            total += hourly
            source = bench_color(plan["sources"][arch], "value")
            instance = bench_color(builder["instance_type"], "value")
            price = bench_color(hourly_price(hourly), "price")
            lines.append(f"  Build {labels[arch]} from {source} on {instance} · {volume} · {price}")
        if len(actions) == 2:
            lines.append("  Both builders will run in parallel.")
        build_cost = (total * ESTIMATED_RUN_MINUTES + disk * len(actions) * ESTIMATED_STOPPED_MINUTES) / 60
        estimate = bench_color(f"~${bench_usd(build_cost)}", "price")
        running = bench_color(f"~{ESTIMATED_RUN_MINUTES} min", "value")
        stopped = bench_color(f"~{ESTIMATED_STOPPED_MINUTES} min", "value")
        maximum = bench_color(f"~${bench_usd(total, maximum=True)}", "limit")
        lines.extend([
            f"  Estimated build cost · {estimate} including disk and public IPv4",
            f"  Per builder · {running} running and {stopped} stopped for image capture",
            f"  If each builder runs until its one-hour deadline · {maximum} total",
            "  Retries, longer waits and snapshots kept during replacement can add costs.",
        ])
        if ssh_ip == "self-ip":
            lookup = bench_color("https://checkip.amazonaws.com", "value")
            lines.append(f"  Builder SSH · only your public IPv4 address, looked up at {lookup}")
        else:
            lines.append(f"  Builder SSH · allow connections from {bench_ssh_ranges(ssh_ip)}")
            if "0.0.0.0/0" in ssh_ip or "::/0" in ssh_ip:
                lines.append("  " + bench_message("WARNING: SSH will be open to the internet."))
    elif not after_build:
        lines.append(f"  No images to build · {bench_color('$0', 'price')} build cost")
    if plan["sources"]:
        snapshot = positive_price(rates.get("snapshot"))
        if not snapshot and actions:
            raise MaintenanceError("Could not get the regional EBS snapshot price. Run `make bootstrap` again before building.")
        if snapshot:
            retained = plan["retained_snapshot_bytes"]
            measured = Decimal(sum(retained.values())) / 1024**3
            missing = len(plan["sources"]) - len(retained)
            estimated = missing * min(size, ESTIMATED_SNAPSHOT_GIB)
            storage = bench_color(f"~${bench_usd(snapshot * (measured + estimated))}/month", "price")
            amounts = []
            if retained:
                amounts.append(bench_color(f"{measured:.2f} GiB", "value") + " measured")
            if missing:
                amounts.append(bench_color(f"{estimated} GiB", "value") + " estimated")
            lines.append(f"  Two snapshots · {storage} for {' + '.join(amounts)}")
            if missing:
                full = bench_color(f"~${bench_usd(snapshot * size * 2)}/month", "limit")
                lines.append(f"  If both disks fill up · {full} at {volume} each")
        else:
            lines.append("  AWS still charges for snapshot storage. " + bench_color("The regional price is unavailable.", "warning"))
    print("\n".join(lines), flush=True)


def _require_private(info, path, *, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        kind = "directory" if directory else "file"
        raise MaintenanceError(f"Cannot verify interrupted maintenance. Use a private {kind} owned by the current user at {path}.")


@contextmanager
def _operation_directory(infra, *, create=False):
    path = infra / ".amis"
    try:
        if create:
            path.mkdir(mode=0o700, exist_ok=True)
        try:
            directory = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        try:
            _require_private(os.fstat(directory), path, directory=True)
            yield directory
        finally:
            os.close(directory)
    except OSError as error:
        raise MaintenanceError(f"Cannot verify interrupted maintenance. Check {path / OPERATION_NAME}.\n{error}") from error


@contextmanager
def _operation_lock(infra, *, create=False):
    with _operation_directory(infra, create=create) as directory:
        if directory is None:
            yield None
            return
        lock_name = "operation.lock"
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(lock_name, flags, 0o600, dir_fd=directory), "wb") as handle:
            _require_private(os.fstat(handle.fileno()), infra / ".amis" / lock_name)
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield directory


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _valid_pid(value):
    return type(value) is int and 0 < value < 2**31


def _validated_operation(operation):
    context = {key: operation[key] for key in OPERATION_CONTEXT}
    if (not re.fullmatch(r"[0-9]{12}", context["account"])
            or not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", context["region"])
            or not all(isinstance(context[key], str) and context[key].isprintable() and context[key].strip()
                       for key in ("profile", "owner"))
            or not _valid_pid(context["pid"])):
        raise ValueError
    if "attempts" in operation:
        attempts = operation["attempts"]
        if operation.keys() - {*OPERATION_CONTEXT, "attempts"} or not isinstance(attempts, dict) or not attempts:
            raise ValueError
    else:
        attempt = {key: value for key, value in operation.items() if key not in OPERATION_CONTEXT}
        attempt.setdefault("active", True)
        attempts = {builder_workspace_arch(attempt["workspace"]): attempt}
    build_ids, process_groups = set(), set()
    for arch, attempt in attempts.items():
        workspace, build_id = attempt["workspace"], attempt["build_id"]
        started_at = attempt["started_at"]
        if (arch is None or builder_workspace_arch(workspace) != arch or builder_workspace_id(workspace) != build_id
                or build_id in build_ids or type(attempt["active"]) is not bool
                or type(attempt.get("temporary_workspace", False)) is not bool
                or not isinstance(started_at, str) or not started_at.isprintable()
                or datetime.fromisoformat(started_at).utcoffset() is None
                or attempt.keys() - {"workspace", "build_id", "started_at", "active", "temporary_workspace", "process_group"}):
            raise ValueError
        build_ids.add(build_id)
        if "process_group" in attempt:
            group_id = attempt["process_group"]
            if not attempt["active"] or not _valid_pid(group_id) or group_id in process_groups:
                raise ValueError
            process_groups.add(group_id)
    return {**context, "attempts": attempts}


def _read_operation(infra, directory):
    if directory is None:
        return None
    path = infra / ".amis" / OPERATION_NAME
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(OPERATION_NAME, flags, dir_fd=directory), "rb") as handle:
            _require_private(os.fstat(handle.fileno()), path)
            return _validated_operation(json.load(handle, object_pairs_hook=_unique_object))
    except FileNotFoundError:
        return None
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise MaintenanceError(f"Cannot verify interrupted maintenance. Check {path}.") from error


def read_operations(infra):
    with _operation_directory(infra) as directory:
        operation = _read_operation(infra, directory)
    if operation is None:
        return {}
    context = {key: operation[key] for key in OPERATION_CONTEXT}
    return {attempt["workspace"]: {**context, **attempt} for attempt in operation["attempts"].values()}


def _write_operation(directory, operation):
    name = f".operation-{secrets.token_hex(8)}"
    with os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory), "wb") as handle:
        try:
            handle.write(json.dumps(operation).encode() + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(name, OPERATION_NAME, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                pass
    os.fsync(directory)


def record_operations(infra, context, attempts):
    with _operation_lock(infra, create=True) as directory:
        if _read_operation(infra, directory) is not None:
            raise MaintenanceError("Run `make bootstrap` to recover the previous AMI build before starting another.")
        try:
            started_at = datetime.now(UTC).isoformat(timespec="seconds")
            temporary = {"temporary_workspace": context["temporary_workspace"]} if "temporary_workspace" in context else {}
            operation = {
                **{key: context[key] for key in ("account", "region", "profile")},
                "owner": socket.gethostname(), "pid": os.getpid(),
                "attempts": {arch: {**attempt, **temporary, "started_at": started_at, "active": True}
                             for arch, attempt in attempts.items()},
            }
            operation = _validated_operation(operation)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise MaintenanceError("Cannot record maintenance without valid builder identities and AWS settings.") from error
        _write_operation(directory, operation)


def _edit_attempt(infra, build_id, *, finish=False, process_group=None):
    with _operation_lock(infra) as directory:
        operation = _read_operation(infra, directory)
        attempts = operation["attempts"] if operation else {}
        arch = next((arch for arch, attempt in attempts.items() if attempt["build_id"] == build_id), None)
        if arch is None:
            if process_group is not None:
                raise MaintenanceError(f"Cannot record a process group for missing build {build_id}.")
            return
        attempt = attempts[arch]
        current = {**operation, **attempt}
        owns_attempt = (operation["owner"], operation["pid"]) == (socket.gethostname(), os.getpid())
        if process_group is not None:
            if not owns_attempt or not attempt["active"]:
                raise MaintenanceError("Only the build controller can record a process group for an active build.")
            if attempt.get("process_group") == process_group:
                return
            if any(entry.get("process_group") == process_group for entry in attempts.values()):
                raise MaintenanceError("The process group belongs to a different build.")
            _require_group_stopped(current)
            attempt["process_group"] = process_group
        elif finish:
            if owns_attempt:
                _require_group_stopped(current)
            else:
                require_inactive(current)
            del attempts[arch]
        elif attempt["active"]:
            if not owns_attempt:
                raise MaintenanceError("Only the build controller can mark its workspace inactive.")
            _require_group_stopped(current)
            attempt["active"] = False
            attempt.pop("process_group", None)
        else:
            return
        if attempts:
            _write_operation(directory, operation)
        else:
            os.unlink(OPERATION_NAME, dir_fd=directory)
            os.fsync(directory)


def finish_operation(infra, build_id):
    _edit_attempt(infra, build_id, finish=True)


def deactivate_operation(infra, build_id):
    _edit_attempt(infra, build_id)


def record_process_group(infra, build_id, group_id):
    if not _valid_pid(group_id):
        raise MaintenanceError("Cannot record an invalid builder process group.")
    _edit_attempt(infra, build_id, process_group=group_id)


def describe_operation(operation):
    return (f"Image build {operation['build_id']} · {operation['workspace']} · {operation['owner']} "
            f"(PID {operation['pid']}) · started {operation['started_at']}"
            + (" · inactive" if operation.get("active") is False else ""))


def _require_group_stopped(operation):
    if "process_group" not in operation:
        return
    group_id = operation["process_group"]
    description = describe_operation(operation)
    try:
        os.killpg(group_id, 0)
    except ProcessLookupError:
        return
    except OSError as error:
        raise MaintenanceError(f"{description}\nCannot verify whether builder process group {group_id} has stopped.") from error
    raise MaintenanceError(f"{description}\nBuilder process group {group_id} is still running. Wait for it to finish before retrying.")


def require_inactive(operation):
    if not operation or operation.get("active") is False:
        return
    description = describe_operation(operation)
    if operation["owner"] != socket.gethostname():
        raise MaintenanceError(f"{description}\nCannot verify whether the previous build process has stopped. Retry from its host.")
    try:
        os.kill(operation["pid"], 0)
    except ProcessLookupError:
        _require_group_stopped(operation)
        return
    except OSError as error:
        raise MaintenanceError(f"{description}\nCannot verify whether the previous build process has stopped.") from error
    raise MaintenanceError(f"{description}\nThe previous build process is still running. Wait for it to finish before retrying.")
