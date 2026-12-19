import json
import os
import shlex
import socket
import sys
import tempfile
from datetime import UTC, datetime
from decimal import Decimal

if __package__:
    from .options import stderr_text
    from .playbooks.filter_plugins.machines import additional_prices, bench_usd, positive_price
    from .playbooks.filter_plugins.session_ownership import builder_workspace_id
else:
    from options import stderr_text
    from playbooks.filter_plugins.machines import additional_prices, bench_usd, positive_price
    from playbooks.filter_plugins.session_ownership import builder_workspace_id


ESTIMATED_RUN_MINUTES = 5
ESTIMATED_STOPPED_MINUTES = 13
ESTIMATED_SNAPSHOT_GIB = 11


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


def preview(context, plan, rates, ssh_ip):
    actions = plan["build"]
    lines = [f"Benchmark AMIs · {context['account']} · {context['region']}"]
    lines.extend(f"  {reason}" for reason in plan["reasons"])
    for arch, image_id in plan["active"].items():
        lines.append(f"  {arch} · {image_id} · {'replace' if arch in actions else 'keep' if plan['sources'] else 'remove'}")
    if plan["delete"]:
        lines.append(f"  Remove {', '.join(plan['delete'])} and the associated project snapshots.")
    if plan["snapshots"]:
        lines.append(f"  Current root snapshots · {', '.join(plan['snapshots'])}")
    size = plan["root_volume_size_gib"]
    if actions:
        disk, ip = additional_prices({"root_volume_size_gib": size, "additional_prices": rates}, datetime.now(UTC))
        if not disk or not ip:
            raise MaintenanceError("Cannot estimate builder costs without prices for the root disk and public IPv4 address.")
        total = Decimal(0)
        for arch in actions:
            builder = rates["builders"][arch]
            hourly = Decimal(builder["hourly_price_usd"]) + disk + ip
            total += hourly
            lines.append(f"  Build {arch} from {plan['sources'][arch]} on {builder['instance_type']} · {size} GiB · ${bench_usd(hourly)}/h")
        build_cost = (total * ESTIMATED_RUN_MINUTES + disk * len(actions) * ESTIMATED_STOPPED_MINUTES) / 60
        lines.extend([
            f"  Estimated build cost · ~${bench_usd(build_cost)} including disk and public IPv4",
            f"  Per builder · ~{ESTIMATED_RUN_MINUTES} min running and ~{ESTIMATED_STOPPED_MINUTES} min stopped for image capture",
            f"  If each builder runs until its one-hour deadline · ~${bench_usd(total, maximum=True)} total",
            "  Retries, longer waits and snapshots kept during replacement can add costs.",
            "  Builder SSH · only your public IPv4 address, looked up at https://checkip.amazonaws.com" if ssh_ip == "self-ip" else f"  Builder SSH · allow connections from {ssh_ip}",
        ])
        if "0.0.0.0/0" in ssh_ip or "::/0" in ssh_ip:
            lines.append("  WARNING: SSH will be open to the internet.")
    else:
        lines.append("  No images to build · $0 build cost")
    if plan["sources"]:
        snapshot = positive_price(rates.get("snapshot"))
        if not snapshot and actions:
            raise MaintenanceError("Could not get the regional EBS snapshot price. Run `make bootstrap` again before building.")
        if snapshot:
            retained = plan["retained_snapshot_bytes"]
            measured = Decimal(sum(retained.values())) / 1024**3
            missing = len(plan["sources"]) - len(retained)
            estimated = missing * min(size, ESTIMATED_SNAPSHOT_GIB)
            storage = bench_usd(snapshot * (measured + estimated))
            amounts = []
            if retained:
                amounts.append(f"{measured:.2f} GiB measured")
            if missing:
                amounts.append(f"{estimated} GiB estimated")
            lines.append(f"  Two snapshots · ~${storage}/month for {' + '.join(amounts)}")
            if missing:
                lines.append(f"  If both disks fill up · ~${bench_usd(snapshot * size * 2)}/month at {size} GiB each")
        else:
            lines.append("  AWS still charges for snapshot storage. The regional price is unavailable.")
    print("\n".join(lines), flush=True)


def read_operation(infra):
    path = infra / ".amis" / "operation.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise MaintenanceError(f"Cannot verify image maintenance through a symbolic link at {path}.")
    try:
        operation = json.loads(path.read_bytes())
        if (not all(isinstance(operation[key], str) and operation[key]
                    for key in ("workspace", "account", "region", "profile", "owner", "build_id", "started_at"))
                or builder_workspace_id(operation["workspace"]) != operation["build_id"]
                or type(operation["pid"]) is not int or operation["pid"] < 1):
            raise ValueError
        return operation
    except FileNotFoundError:
        return None
    except (ValueError, TypeError, KeyError) as error:
        raise MaintenanceError(f"Cannot verify interrupted maintenance. Check {path}.") from error


def record_operation(infra, context, workspace, build_id):
    path = infra / ".amis" / "operation.json"
    if read_operation(infra):
        raise MaintenanceError("Run `make bootstrap` to recover the previous AMI build before starting another.")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    operation = {
        **context, "workspace": workspace, "build_id": build_id, "pid": os.getpid(),
        "owner": socket.gethostname(), "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(json.dumps(operation).encode())
    os.replace(stream.name, path)


def finish_operation(infra, build_id):
    operation = read_operation(infra)
    if operation and operation["build_id"] == build_id:
        (infra / ".amis" / "operation.json").unlink()


def describe_operation(operation):
    return (f"Image build {operation['build_id']} · {operation['workspace']} · {operation['owner']} "
            f"(PID {operation['pid']}) · started {operation['started_at']}")


def require_inactive(operation):
    if operation and operation["owner"] == socket.gethostname():
        try:
            os.kill(operation["pid"], 0)
        except ProcessLookupError:
            return
        raise MaintenanceError(f"{describe_operation(operation)}\nThe previous build process is still running. Wait for it to finish before retrying.")
