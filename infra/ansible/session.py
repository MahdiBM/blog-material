import fcntl
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

if __package__:
    from . import maintenance
    from .ami import ARCHITECTURES, PROJECT, UNCAPTURED_PHASES, ImageError, Images, builder_name, resource_id
    from .builder import BuilderLog
    from .config import CONFIG_NAME, read_config, read_defaults
    from .options import parse_options, resume_arguments, stderr_text, valid_session_name
    from .playbooks.filter_plugins.machines import architecture_color
    from .playbooks.filter_plugins.session_ownership import builder_workspace_arch
    from .playbooks.filter_plugins.terminal import bench_color, bench_message, bench_palette
else:
    import maintenance
    from ami import ARCHITECTURES, PROJECT, UNCAPTURED_PHASES, ImageError, Images, builder_name, resource_id
    from builder import BuilderLog
    from config import CONFIG_NAME, read_config, read_defaults
    from options import parse_options, resume_arguments, stderr_text, valid_session_name
    from playbooks.filter_plugins.machines import architecture_color
    from playbooks.filter_plugins.session_ownership import builder_workspace_arch
    from playbooks.filter_plugins.terminal import bench_color, bench_message, bench_palette


INFRA = Path(__file__).resolve().parent.parent
TERRAFORM = INFRA / "terraform"
SESSIONS = INFRA / ".sessions"
WORKSPACES = TERRAFORM / "terraform.tfstate.d"
LOCKS = SESSIONS / ".locks"
SHARED_PLAYBOOKS = {"prepare-for-bootstrap", "check-quota", "list-machine-prices", "check-bootstrap", "image-costs", "overview"}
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


def state_instances(resources, mode, kind, name):
    for resource in resources:
        if resource.get("module"):
            continue
        if (resource["mode"], resource.get("type"), resource.get("name")) != (mode, kind, name):
            continue
        for instance in resource["instances"]:
            if not instance.get("deposed"):
                yield resource.get("provider"), instance.get("attributes") or {}


def saved_instance(resources, instance_id):
    return next((instance for _, instance in state_instances(resources, "managed", "aws_instance", "bench")
                 if instance.get("id") == instance_id), {})


def instance_tags(instance):
    return {**(instance.get("tags_all") or {}), **(instance.get("tags") or {})}


def builder_image(instance):
    tags = instance_tags(instance)
    if tags.get(f"{PROJECT}-purpose") == "builder":
        return {"mode": "builder", "build_id": tags.get(f"{PROJECT}-build-id")}
    return {}


def add_instance_details(record, instance, *, overview):
    devices = instance.get("root_block_device") or []
    if len(devices) == 1:
        device = devices[0]
        if device.get("volume_size"):
            record.setdefault("root_volume_size_gib", device["volume_size"])
        if overview and resource_id(device.get("volume_id"), "vol"):
            record["root_volume_id"] = device["volume_id"]
    ami = instance.get("ami")
    if not record.get("image"):
        image = {"id": ami} if ami else {}
        image.update(builder_image(instance))
        if image:
            record["image"] = image


def saved_aws_context(resources, provider, kind, field):
    if not provider:
        return None
    matches = [instance for source, instance in state_instances(resources, "data", kind, "current") if source == provider]
    return matches[0].get(field) if len(matches) == 1 else None


def overview_instance_hint(name, record, resources):
    matches = list(state_instances(resources, "managed", "aws_instance", "bench"))
    if len(matches) != 1:
        return None
    provider, instance = matches[0]
    instance_id = instance.get("id")
    tags = instance_tags(instance)
    if not resource_id(instance_id, "i") or tags.get(f"{PROJECT}-session-costs", name) != name:
        return None

    arn = re.fullmatch(r"arn:[a-z0-9-]+:ec2:([a-z0-9-]+):([0-9]{12}):instance/(.+)", instance.get("arn") or "")
    if arn:
        region, account, arn_id = arn.groups()
        if arn_id != instance_id:
            return None
    else:
        account = saved_aws_context(resources, provider, "aws_caller_identity", "account_id")
        region = instance.get("region") or saved_aws_context(resources, provider, "aws_region", "region")
    if any(value and record.get(key) not in (None, value) for key, value in (("account_id", account), ("region", region))):
        return None

    market_options = instance.get("instance_market_options")
    market = (market_options or [{}])[0].get("market_type")
    if instance.get("spot_instance_request_id"):
        market = "spot"
    elif market_options == []:
        market = "on-demand"
    hint = {"instance_id": instance_id}
    hint.update({key: value for key, value in (
        ("account_id", record.get("account_id") or account), ("region", record.get("region") or region),
        ("instance_type", instance.get("instance_type")), ("availability_zone", instance.get("availability_zone")),
        ("market", market),
    ) if isinstance(value, str) and value})
    add_instance_details(hint, instance, overview=True)
    return hint


def session_record(name, *, overview=False):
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
        outputs = data.get("outputs", {}) if overview else data["outputs"]
        record = {
            key: outputs[key]["value"]
            for key in ("session_name", "account_id", "region", "instance_id", "instance_type", "market",
                        "availability_zone", "deadline_unix", "hourly_price_usd", "root_volume_size_gib", "additional_prices", "image")
            if key in outputs
        }
        if record.get("instance_id"):
            add_instance_details(record, saved_instance(data["resources"], record["instance_id"]), overview=overview)
        elif overview:
            record.pop("instance_id", None)
            if hint := overview_instance_hint(name, record, data["resources"]):
                record["instance_hint"] = hint
        elif not record.get("image"):
            for _, instance in state_instances(data["resources"], "managed", "aws_instance", "bench"):
                if builder := builder_image(instance):
                    record["image"] = builder
                    break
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
    arch = builder_workspace_arch(key.removeprefix("session-")) if key.startswith("session-") else None
    lock_name = f"builder-{arch}" if arch else key
    with (LOCKS / lock_name).open("a") as handle:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(handle, mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError as error:
            if key.startswith("session-"):
                raise SessionError(
                    f"Session `{key.removeprefix('session-')}` is busy. `make status` shows all sessions."
                ) from error
            if key == "maintenance":
                operations = maintenance.read_operations(INFRA)
                if operations:
                    details = "\n".join(maintenance.describe_operation(item) for item in operations.values())
                    raise SessionError(f"{details}\nYou can check each builder with `make status`.") from error
                raise SessionError("Another terminal is launching an instance or updating AMIs. Wait for it to finish.") from error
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


def is_builder(name, record):
    if (record.get("image") or {}).get("mode") == "builder":
        return True
    if not builder_workspace_arch(name):
        return False
    if name in maintenance.read_operations(INFRA):
        return True
    return any(item["workspace"] == name for _, _, item in pending_builders())


def separate_sessions():
    sessions, builders = [], []
    for name in candidate_names():
        record = session_record(name)
        if record is not None:
            (builders if is_builder(name, record) else sessions).append(name)
    return sessions, builders


def add_pending_builder(record, account, region, pending):
    if record.get("invalid"):
        return
    hint = record.get("instance_hint", {})
    known = {**record, **hint}
    expected_image = {"mode": "builder", "build_id": pending["build_id"]}
    images = [item["image"] for item in (record, hint) if item.get("image")]
    if any(image.get(key) != value for image in images for key, value in expected_image.items()):
        return
    source = (pending.get("source") or {}).get("id")
    if source and any(image.get("id") not in (None, source) for image in images):
        return
    context = {"account_id": account, "region": region}
    if pending["instance_id"]:
        context["instance_id"] = pending["instance_id"]
    if any(known.get(key) not in (None, value) for key, value in context.items()):
        return
    if source:
        expected_image.update(id=source, source_id=source)
    image = {**expected_image, **(images[0] if images else {})}
    record["image"] = image
    if (instance_id := known.get("instance_id") or pending["instance_id"]) and not record.get("instance_id"):
        record["instance_hint"] = {**hint, **context, "instance_id": instance_id, "image": image}


def pending_builders(locations=(), *, warn=False):
    root = INFRA / ".amis"
    if root.is_symlink():
        if warn:
            return
        raise SessionError(f"Cannot verify builders through a symbolic link at {root}.")
    locations = set(locations) | {(path.parent.name, path.stem) for path in root.glob("*/*.json")}
    for account, region in sorted(locations):
        try:
            pending = Images(account, region, infra=INFRA).state()["pending"]
        except (ImageError, OSError) as error:
            if not warn:
                raise
            report(str(error), warning=True)
            continue
        for attempt in pending.values():
            yield account, region, attempt


def add_build_records(records):
    try:
        operations = maintenance.read_operations(INFRA)
    except (maintenance.MaintenanceError, OSError) as error:
        report(str(error), warning=True)
        operations = {}
    locations = set()
    for name, operation in operations.items():
        locations.add((operation["account"], operation["region"]))
        record = records.setdefault(name, {})
        record["needs_recovery"] = True
        record["operation"] = maintenance.describe_operation(operation)
    for account, region, pending in pending_builders(locations, warn=True):
        name = pending["workspace"]
        record = records.setdefault(name, {})
        operation = operations.get(name)
        if "operation" not in record:
            record["operation"] = f"Image build {pending['build_id']} · {account} · {region} · owner unknown"
            if pending.get("started_at"):
                record["operation"] += f" · started {pending['started_at']}"
        elif not operation or (account, region, pending["build_id"]) != (operation["account"], operation["region"], operation["build_id"]):
            record["inventory_conflict"] = True
            continue
        record["needs_recovery"] = True
        info = [pending["phase"], pending["image_id"], pending["snapshot_id"]]
        record["operation"] += " · " + " · ".join(filter(None, info))
        add_pending_builder(record, account, region, pending)


def overview_records():
    records = {}
    for name in candidate_names():
        try:
            record = session_record(name, overview=True)
        except SessionError:
            record = {"invalid": True}
        if record is not None:
            records[name] = record
    add_build_records(records)
    names = {path.name.removeprefix("session-") for path in LOCKS.glob("session-*")}
    names.update(name for name, record in records.items() if record.get("operation"))
    for name in names:
        if valid_session_name(name, existing=True):
            try:
                with lock(f"session-{name}", shared=True):
                    pass
            except SessionError:
                records.setdefault(name, {})["busy"] = True
    return {name: records[name] for name in sorted(records)}


def bootstrap_issue():
    folder = TERRAFORM / "bootstrap"
    try:
        expected = read_defaults(INFRA / CONFIG_NAME)["bootstrap"]["policy_id"]
    except (OSError, ValueError) as error:
        return f"Cannot read the required bootstrap version.\n{error}"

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

    if record is not None and is_builder(name, record) and target not in ("down", "status"):
        raise SessionError(f"`{name}` is an image builder. Run `make status` or clean up an abandoned builder with `make down ARGS='--name {name}'`.")
    check_bootstrap(target)
    return record


def prepare(*targets):
    with lock("dependencies", wait=True):
        subprocess.run(
            [os.environ.get("BENCH_MAKE", "make"), "--no-print-directory", "-s", *targets, "ARGS="],
            cwd=INFRA.parent, check=True,
        )


def playbook(target, arguments, name=None, *, log=None, **variables):
    play = "machines" if target == "list-machine-prices" else target
    command = ["uv", "run", "--locked", "--no-sync", "ansible-playbook"]
    if target in SHARED_PLAYBOOKS:
        command.extend(["-i", "inventory/benchmark.yml"])
    command.extend([f"playbooks/{play}.yml", *arguments])
    if variables:
        command.extend(["-e", json.dumps(variables)])
    env = dict(os.environ, TF_WORKSPACE=name or "default", BENCH_SESSION_NAME=name or "")
    if log:
        log.run(command, env=env, step="setup" if target == "up" else "cleanup", setup=target == "up")
    else:
        subprocess.run(command, env=env, check=True)


def read_playbook_result(target, variable, **variables):
    with tempfile.TemporaryDirectory(prefix="benchmark-") as workspace:
        path = Path(workspace) / "result.json"
        playbook(target, [], **{variable: str(path)}, **variables)
        return json.loads(path.read_bytes())


def down_builder(name, *, log=None):
    down(name, [], log=log)
    workspace = WORKSPACES / name
    operation = maintenance.read_operations(INFRA).get(name)
    if not operation or operation.get("temporary_workspace") is not True or not workspace.exists():
        return
    if (WORKSPACES.is_symlink() or workspace.is_symlink() or any(
        path.is_symlink() or not path.is_file() or path.name not in {"terraform.tfstate", "terraform.tfstate.backup"}
        for path in workspace.iterdir()
    )):
        raise maintenance.MaintenanceError(f"Unexpected files in {workspace}. Check the local builder workspace before recovery.")
    env = dict(os.environ, TF_WORKSPACE="default")
    for key in ("TF_CLI_ARGS", "TF_CLI_ARGS_workspace"):
        env.pop(key, None)
    try:
        color_args = ["-no-color"] if log or not bench_palette(None) else []
        command = ["terraform", "workspace", "delete", *color_args, name]
        if log:
            log.run(command, cwd=TERRAFORM, env=env, step="workspace cleanup")
        else:
            subprocess.run(command, cwd=TERRAFORM, env=env, check=True)
    except (OSError, subprocess.CalledProcessError) as error:
        raise maintenance.MaintenanceError(
            f"AWS cleanup succeeded. Could not remove local builder workspace {workspace}. Run `make bootstrap` to retry."
        ) from error
    if workspace.exists():
        raise maintenance.MaintenanceError(f"Builder state remains at {workspace}. Check the workspace before recovery.")


def finish_builder_cleanup(images, name, build_id, *, log=None):
    try:
        if images.clear_uncaptured(build_id, workspace=name):
            maintenance.finish_operation(INFRA, build_id)
            return
        message = f"Build {build_id} may have created an AMI. You can recover it with `make bootstrap`."
    except (ImageError, maintenance.MaintenanceError, OSError) as error:
        message = f"Could not clear build {build_id}. You can recover it with `make bootstrap`.\n{error}"
    if log:
        log.progress(message)
    else:
        report(message, warning=True)


def build_image(images, plan, build, ssh_ip, log):
    arch, name, image = build["architecture"], build["workspace"], build["image"]
    build_id = image["build_id"]
    options = {"session_name": name, "type": build["instance_type"], "market": "on-demand", "hours": "1", "ssh_ip": ssh_ip}
    instance_id = candidate = None
    try:
        if log.cancel.is_set():
            raise KeyboardInterrupt
        instance = bench_color(build["instance_type"], "value")
        log.progress(f"{bench_color('Launching', 'progress')} {instance} and setting up Swift…")
        playbook("up", [], name, log=log, bench_options=options, bench_builder=True, bench_build=build,
                 bench_root_volume_size_gib=plan["root_volume_size_gib"], interactive=False)
        record = session_record(name)
        if not record or not record.get("instance_id") or (record.get("image") or {}).get("id") != image["id"]:
            raise SessionError(f"Cannot verify the instance for builder `{name}`. No image was captured.")
        check_builder_record(name, record, build, build_id)
        instance_id = record["instance_id"]
        ready = directory(name) / "image-ready.json"
        expected = {"instance_id": instance_id, "build_id": build_id}
        if ready.is_symlink() or not ready.is_file() or json.loads(ready.read_bytes()) != expected:
            raise SessionError(f"Cleanup was not confirmed for builder `{name}`. No image was captured.")
        log.progress("Setup complete. Stopping the builder and waiting for AWS to create the AMI and snapshot. "
                     "This can take 10 minutes or longer.")
        candidate = images.capture(arch, plan, build_id, instance_id, cancel=log.cancel, progress=log.progress)
    except ImageError as error:
        log.progress(f"Image capture failed. {error}\nBuilder cleanup leaves any AMI and snapshot in place.\n"
                     f"Full log at {shlex.quote(str(log.path))}")
        raise
    finally:
        try:
            if not log.safe_to_clean:
                raise SessionError("A builder process may still be running.")
            current = session_record(name)
            if current is not None:
                check_builder_record(name, current, build, build_id, instance_id, source_id=image["id"])
            if current is not None or (WORKSPACES / name).exists():
                log.progress(f"Cleaning up temporary builder `{name}`…")
                down_builder(name, log=log)
            if candidate is None:
                finish_builder_cleanup(images, name, build_id, log=log)
        except (subprocess.CalledProcessError, SessionError, maintenance.MaintenanceError, OSError, KeyboardInterrupt) as error:
            message = (f"Cleanup of builder `{name}` is unconfirmed. Compute or disk billing may continue. "
                       "An interrupted launch may have no deadline. You can check `make status` and clean up with "
                       f"`make down ARGS='--name {name}'` once all builder processes have stopped.")
            if isinstance(error, (SessionError, maintenance.MaintenanceError)):
                message = f"{error}\n{message}"
            if candidate is not None:
                raise SessionError(message) from error
            log.progress(message)
    if log.cancel.is_set():
        raise KeyboardInterrupt
    try:
        images.publish(arch, plan, build_id, cancel=log.cancel, progress=log.progress)
    except ImageError as error:
        log.progress(f"AMI verification failed. {error}\nFull log at {shlex.quote(str(log.path))}")
        raise
    maintenance.finish_operation(INFRA, build_id)
    log.progress(f"AMI ready · {candidate['image_id']} · snapshot {candidate['snapshot_id']}")


def announce_builders(logs):
    building = bench_color("Building", "progress")
    architectures = " and ".join(bench_color(arch, architecture_color(arch)) for arch in logs)
    if len(logs) == 1:
        print(f"{building} the {architectures} AMI...")
        print("To follow the builder’s output, run this command in another terminal.")
    else:
        print(f"{building} {architectures} AMIs in parallel...")
        print("To follow both builders, run these commands in separate terminals.")
    for log in logs.values():
        command = f"tail -F -n30 {shlex.quote(str(log.path))}"
        print(f"  {bench_color(command, 'command')}")
    print(flush=True)


def reserve_builders(images, context, plan, attempts, logs, cancel):
    if cancel.is_set():
        raise KeyboardInterrupt
    with ExitStack() as rollback:
        selections = images.begin(plan, attempts)
        rollback.callback(images.cancel_reservations, attempts)
        maintenance.record_operations(INFRA, {**context, "temporary_workspace": True}, attempts)
        for attempt in attempts.values():
            rollback.callback(maintenance.finish_operation, INFRA, attempt["build_id"])
        announce_builders(logs)
        if cancel.is_set():
            raise KeyboardInterrupt
        rollback.pop_all()
    return selections


def build_images(images, context, plan, builders, ssh_ip):
    attempts, resources, logs = {}, {}, {}
    cancel = threading.Event()
    start = threading.Event()
    selections = None
    interrupted = False

    def worker(arch):
        ready.wait()
        start.wait()
        if selections is None:
            return
        build = {**context, **builders[arch], "workspace": attempts[arch]["workspace"], "image": selections[arch], "architecture": arch}
        build_image(images, plan, build, ssh_ip, logs[arch])

    def interrupt(signum=None, frame=None):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            cancel.set()

    with ExitStack() as stack:
        for arch in ARCHITECTURES:
            if arch not in plan["build"]:
                continue
            build_id = secrets.token_hex(6)
            name = builder_name(arch, build_id)
            attempts[arch] = {"workspace": name, "build_id": build_id}
            resources[arch] = stack.enter_context(ExitStack())
            resources[arch].enter_context(lock(f"session-{name}"))
            if session_record(name) is not None or (WORKSPACES / name).exists():
                raise SessionError(f"A workspace already uses `{name}`. You can retry with `make bootstrap`.")
            on_start = partial(maintenance.record_process_group, INFRA, build_id)
            logs[arch] = resources[arch].enter_context(BuilderLog(arch, cancel, on_start=on_start))
        if threading.current_thread() is threading.main_thread():
            previous = signal.signal(signal.SIGINT, interrupt)
            stack.callback(signal.signal, signal.SIGINT, previous)
        ready = threading.Barrier(len(attempts) + 1)
        failures = []
        with ThreadPoolExecutor(max_workers=len(attempts)) as pool:
            try:
                futures = {pool.submit(worker, arch): arch for arch in attempts}
                ready.wait()
                selections = reserve_builders(images, context, plan, attempts, logs, cancel)
            finally:
                if selections is None:
                    ready.abort()
                start.set()
            for future in as_completed(futures):
                arch = futures[future]
                log = logs[arch]
                error = future.exception()
                if error is not None:
                    if isinstance(error, KeyboardInterrupt):
                        interrupt()
                    else:
                        failures.append(error)
                    if log.safe_to_clean:
                        try:
                            maintenance.deactivate_operation(INFRA, attempts[arch]["build_id"])
                        except maintenance.MaintenanceError as state_error:
                            log.progress(f"Could not mark the builder inactive. {state_error}")
                    if not isinstance(error, (ImageError, subprocess.CalledProcessError, KeyboardInterrupt)):
                        log.progress(f"Build failed. {error}\nFull log at {shlex.quote(str(log.path))}")
                resources[arch].close()
        if cancel.is_set():
            if maintenance.read_operations(INFRA):
                report("Some AMI builds are unresolved. You can check `make status` and recover with `make bootstrap`.", warning=True)
            raise KeyboardInterrupt
        if failures:
            raise failures[0]


def check_builder_record(name, record, context, build_id, instance_id=None, *, source_id=None):
    image = record.get("image") or {}
    expected = {"account_id": context["account"], "region": context["region"]}
    if instance_id:
        expected["instance_id"] = instance_id
    matches = image.get("mode") == "builder" and image.get("build_id") == build_id
    if (((record.get("instance_id") or image) and not matches)
            or (source_id and image.get("id") not in (None, source_id))
            or any(record.get(key, value) != value for key, value in expected.items())):
        raise SessionError(f"The recorded build does not match builder `{name}`. Check `make status` before cleanup.")


def check_named_builder(name, record):
    operation = maintenance.read_operations(INFRA).get(name)
    if operation:
        maintenance.require_inactive(operation)
        check_builder_record(name, record, operation, operation["build_id"])
    owner = operation
    locations = [(operation["account"], operation["region"])] if operation else []
    for account, region, attempt in pending_builders(locations):
        if attempt["workspace"] != name:
            continue
        context = {"account": account, "region": region, "build_id": attempt["build_id"]}
        if owner and any(owner[key] != value for key, value in context.items()):
            raise SessionError(f"Conflicting records for builder `{name}`. You can check the ownership with `make status`.")
        check_builder_record(name, record, context, attempt["build_id"], attempt["instance_id"], source_id=attempt.get("source", {}).get("id"))
        owner = context
    return operation


def confirm_recovery(context, pending, operation, *, destroy):
    attempt = pending or operation
    name, build_id = attempt["workspace"], attempt["build_id"]
    record = session_record(name)
    if record is not None:
        check_builder_record(name, record, context, build_id, attempt.get("instance_id"), source_id=attempt.get("source", {}).get("id"))
        playbook("down", [], name, bench_preflight_only=True)
    description = maintenance.describe_operation(operation) if operation else (
        f"Image build {build_id} · {name} · started {attempt['started_at']}"
    )
    print(f"{description}\nLast recorded stage · {attempt.get('phase', 'preparation')}", flush=True)
    for key in ("instance_id", "image_id", "snapshot_id", "deadline_unix"):
        value = attempt.get(key) or (record or {}).get(key)
        if value:
            print(f"  {key}: {value}")
    cleanup_builder = record is not None or (WORKSPACES / name).exists()
    prompt = ["Check that the previous build process and its child processes have stopped."]
    if cleanup_builder:
        prompt.append(f"Recovery will clean up builder `{name}`.")
    discard = None
    if not pending or pending["phase"] in UNCAPTURED_PHASES:
        action = "clear the interrupted build record"
    elif pending.get("discard_reason"):
        prompt.append(pending["discard_reason"])
        prompt.append("Recovery will leave published AMIs and their snapshots untouched.")
        action = f"discard only the resources for build {build_id}"
        discard = pending
    elif not destroy and pending["phase"] != "discarding":
        action = "verify the pending AMI and keep it if it passes"
    else:
        action = "delete the pending AMI and snapshot"
        discard = pending
    answer = "0" if discard else "1"
    prompt.append(f"Type {answer} to {action}. Any other input cancels.")
    maintenance.confirm("\n".join(prompt), answer)
    if cleanup_builder:
        down_builder(name)
    return discard


def recover_images(images, context, plan, *, destroy=False):
    operations = maintenance.read_operations(INFRA)
    owners = {builder_workspace_arch(name): operation for name, operation in operations.items()}
    pending = plan["pending"]
    attempts = owners | pending
    if len({entry["build_id"] for entry in attempts.values()}) != len(attempts):
        raise SessionError("Multiple builders have the same build ID. Check the records in `infra/.amis/`.")
    with ExitStack() as stack:
        for arch in ARCHITECTURES:
            if arch not in attempts:
                continue
            attempt, operation = attempts[arch], owners.get(arch)
            name = attempt["workspace"]
            if builder_workspace_arch(name) != arch or not valid_session_name(name):
                raise SessionError("Invalid builder workspace in the recovery record.")
            if operation:
                if any(operation[key] != value for key, value in context.items()):
                    raise SessionError("The interrupted build used a different AWS account, region or profile. "
                                       "Restore the original AWS settings before retrying.")
                if any(operation[key] != attempt[key] for key in ("build_id", "workspace")):
                    raise SessionError("The pending AMI and the interrupted build refer to different builders. "
                                       "Check the records in `infra/.amis/`.")
                maintenance.require_inactive(operation)
            stack.enter_context(lock(f"session-{name}"))
        if operations != maintenance.read_operations(INFRA):
            raise SessionError("Builder ownership changed during recovery. You can review the builds with `make status`.")
        decisions = {}
        for arch in ARCHITECTURES:
            if arch in attempts:
                decisions[arch] = confirm_recovery(context, pending.get(arch), owners.get(arch), destroy=destroy)
        failures = []
        for arch, discard in decisions.items():
            attempt = attempts[arch]
            build_id = attempt["build_id"]
            try:
                if arch in pending:
                    current = plan["pending"].get(arch)
                    if not current or any(current[key] != attempt[key] for key in ("workspace", "build_id", "phase")):
                        raise SessionError(f"Build {build_id} changed after confirmation. You can review it with `make bootstrap`.")
                    images.recover(build_id, discard=discard)
                if arch in owners:
                    maintenance.finish_operation(INFRA, build_id)
            except ImageError as error:
                failures.append(f"{arch} · {error}")
            plan = images.plan(destroy=destroy)
        if failures:
            target = "unbootstrap" if destroy else "bootstrap"
            raise SessionError("\n".join([*failures, f"You can retry recovery with `make {target}`."]))
    if plan["pending"] or maintenance.read_operations(INFRA):
        raise SessionError("Some AMI builds remain unresolved. You can check `make status` and recover with `make bootstrap`.")
    return plan


def reconcile_images(context, automatic, ssh_ip, *, destroy=False):
    images = Images(**context)
    plan = images.plan(destroy=destroy)
    if plan["pending"] or maintenance.read_operations(INFRA):
        prepare("session-init")
        plan = recover_images(images, context, plan, destroy=destroy)
    if destroy:
        playbook("check-bootstrap", [], bootstrap_action="unbootstrap")
        rates = {}
    else:
        rates = read_playbook_result("image-costs", "image_rates_file", image_architectures=plan["build"],
                                     bench_account_id=context["account"], bench_region=context["region"])
    maintenance.preview(context, plan, rates, ssh_ip)
    if not plan["build"] and not plan["delete"]:
        return
    if destroy:
        print("The AMIs and snapshots will be deleted before Terraform removes the shared resources. "
              "Cancelling Terraform won't restore them.", flush=True)
    if not automatic:
        action = "approve the AMI changes"
        if not plan["build"]:
            action = "remove the selected AMIs and their snapshots"
        elif ssh_ip == "self-ip":
            action += " and the public IPv4 lookup"
        maintenance.confirm(f"Press Enter to {action}. Press Ctrl+C to cancel.")
    current = plan
    if plan["build"]:
        prepare("session-init")
        build_images(images, context, plan, rates["builders"], ssh_ip)
        current = images.plan()
    if current["pending"] or maintenance.read_operations(INFRA) or current["build"] or set(current["delete"]) - set(plan["delete"]):
        raise SessionError("The AMI plan changed during the build. Run `make bootstrap` to review it.")
    if current["delete"]:
        current = images.retire(current)
    if plan["build"]:
        maintenance.preview(context, current, rates, ssh_ip, after_build=True)


def bootstrap(target, options, arguments):
    destroy = target == "unbootstrap"
    reconcile, automatic = maintenance.terraform_options(target, arguments)
    folder = TERRAFORM / "bootstrap"
    path = INFRA / CONFIG_NAME
    with lock("project"):
        if destroy:
            sessions, builders = separate_sessions()
            if sessions:
                raise SessionError("Sessions remain in this checkout. `make status` shows which sessions still need cleanup.")
            budget = {"alerts_email": "unbootstrap@destroy.invalid", "monthly_budget_usd": 1}
        else:
            config = read_config(path)
            budget = config["bootstrap"]
        for pattern in ("terraform.tfvars", "terraform.tfvars.json", "*.auto.tfvars", "*.auto.tfvars.json"):
            for source in folder.glob(pattern):
                if destroy:
                    raise SessionError(f"Terraform automatically loads {source}. Move it out of the bootstrap directory before retrying.")
                raise SessionError(
                    f"Terraform would load {source} over the configured budget and alerts. "
                    "Keep those settings under bootstrap in infra/config.local.json and move the Terraform file out of this directory."
                )
        prepare("plugin-cache", "ansible-dependencies")
        action = "check-sessions" if destroy and reconcile else target
        context = read_playbook_result("check-bootstrap", "bench_context_file", bootstrap_action=action,
                                       bench_known_session_names=builders if destroy else [])
        color_args = [] if bench_palette(None) else ["-no-color"]
        subprocess.run(["terraform", "init", *color_args, "-input=false", "-lockfile=readonly"], cwd=folder, check=True)
        if destroy and reconcile:
            reconcile_images(context, automatic, None, destroy=True)
        env = dict(
            os.environ,
            TF_VAR_alerts_email=budget["alerts_email"],
            TF_VAR_monthly_budget_usd=json.dumps(budget["monthly_budget_usd"]),
            TF_VAR_additional_budget_alerts_usd=json.dumps(budget.get("additional_budget_alerts_usd") or []),
        )
        if "-no-color" not in arguments:
            arguments = [*color_args, *arguments]
        subprocess.run(["terraform", "destroy" if destroy else "apply", *arguments], cwd=folder, env=env, check=True)
    if not destroy and reconcile:
        with lock("project", shared=True):
            if config != read_config(path):
                raise SessionError("Configuration changed while Terraform ran. Review it and run `make bootstrap` again.")
            check_bootstrap("up")
            reconcile_images(context, automatic, options.get("ssh_ip", "self-ip"))


def down(name, arguments, *, log=None):
    playbook("down", arguments, name, log=log, bench_preflight_only=False)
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
        "Benchmark sessions selected for cleanup\n"
        f"{sessions}\n\n"
        "To remove one session, press Ctrl+C and run `make down ARGS='--name <name>'`.\n"
        "Press Enter to confirm cleanup of all listed sessions or Ctrl+C to cancel."
    )
    print(stderr_text(prompt), file=sys.stderr, flush=True)
    if sys.stdin.readline() != "\n":
        raise SessionError("Stopped, nothing was removed.")


def down_all(names, arguments, builders=()):
    prepare("ansible-dependencies", "session-init")
    playbook("check-bootstrap", [], bootstrap_action="check-sessions", bench_known_session_names=[*names, *builders])
    if builders:
        print(bench_message(f"Skipping AMI builders ({', '.join(builders)}). Check `make status` before removing a builder by name."))
    for name in builders:
        playbook("down", [], name, bench_preflight_only=True)
    if not names:
        print("No benchmark sessions remain in this checkout.")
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
        print(f"Removed all benchmark sessions ({', '.join(completed)}).")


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


def handle_image_defect(name):
    marker = directory(name) / "image-defect.json"
    if marker.is_symlink() or not marker.is_file():
        return
    record = session_record(name) or {}
    image = record.get("image") or {}
    defect = json.loads(marker.read_bytes())
    if not (image.get("mode") == "ami" and record.get("instance_id") and defect.get("instance_id") == record["instance_id"]
            and image.get("id") and defect.get("image_id") == image["id"] and defect.get("reason")):
        raise SessionError(f"Image failure does not match the newly launched instance. Check `make status ARGS='--name {name}'`.")
    report(f"AMI {image['id']} failed verification. {str(defect['reason']).rstrip('.')}. "
           "Cleaning up the new session. Run `make bootstrap` to replace the AMI.")
    try:
        with lock("image-record", wait=True):
            Images(record["account_id"], record["region"], defect["profile"]).defect(image["id"], defect["reason"])
    finally:
        try:
            down(name, [])
        except (subprocess.CalledProcessError, SessionError, OSError, KeyboardInterrupt) as error:
            deadline = datetime.fromtimestamp(record["deadline_unix"], UTC).isoformat() if record.get("deadline_unix") else "unknown"
            raise SessionError(
                f"Termination of {record['instance_id']} is unconfirmed. Billing may continue until the deadline "
                f"({deadline}). Run `make down ARGS='--name {name}'` now."
            ) from error


def report_interrupted_setup(name):
    record = session_record(name)
    if record is None:
        return
    if record.get("instance_id") and record.get("deadline_unix"):
        deadline = datetime.fromtimestamp(record["deadline_unix"], UTC).isoformat()
        notice = f"Billing may continue until the scheduled deadline of {deadline}. Resume setup with `make up ARGS='--name {name}'`."
    else:
        notice = "Launch is incomplete. Billable resources may exist without a termination deadline."
    report(f"{notice} Check `make status` or clean up with `make down ARGS='--name {name}'`.", warning=True)


def run(target, arguments):
    os.environ["TF_WORKSPACE"] = "default"
    os.environ["BENCH_MAKE_TARGET"] = target
    os.environ["BENCH_MAKE_ARGS"] = json.dumps(arguments)
    if target == "ssh":
        return connect(*parse_options(target, arguments))
    options, native = parse_options(target, arguments)
    if target in ("bootstrap", "unbootstrap"):
        with lock("maintenance"):
            bootstrap(target, options, native)
        return
    if target in SHARED_PLAYBOOKS:
        prepare("ansible-dependencies")
        playbook(target, native)
        return
    if target == "down" and "session_name" not in options:
        with lock("project"):
            names, builders = separate_sessions()
            if names and not options.get("all_sessions"):
                confirm_down_all(names)
            check_bootstrap(target)
            down_all(names, native, builders)
        return
    if target == "status" and "session_name" not in options:
        check_bootstrap(target)
        records = overview_records()
        prepare("ansible-dependencies")
        playbook("overview", native, bench_known_sessions=records)
        return
    name = options["session_name"]
    new_session = target == "up" and "type" in options
    if new_session and ANSIBLE_PREVIEW.isdisjoint(native):
        if any(flag.startswith(("--start-at", "--step", "--skip-tags", "--extra", "-e", "--limit", "-l")) for flag in native):
            raise SessionError("New instances require the full launch checks. Omit host limits, task overrides and extra variables.")
    with (lock("maintenance", shared=True) if new_session else nullcontext()), lock("project", shared=True), lock(f"session-{name}"):
        record = check_selection(target, options, arguments)
        if new_session and maintenance.read_operations(INFRA):
            raise SessionError("Run `make bootstrap` to recover the interrupted AMI build before launching another instance.")
        prepare("ansible-dependencies", "session-init")
        if target == "down":
            if is_builder(name, record):
                operation = check_named_builder(name, record)
                if not ANSIBLE_PREVIEW.isdisjoint(native):
                    return down(name, native)
                down_builder(name)
                if operation:
                    images = Images(operation["account"], operation["region"], operation["profile"], infra=INFRA)
                    finish_builder_cleanup(images, name, operation["build_id"])
                return
            return down(name, native)
        extra = {"bench_options": options}
        if target in ("up", "extend", "status") and record and "root_volume_size_gib" in record:
            extra["bench_recorded_volume_size_gib"] = record["root_volume_size_gib"]
        if record and record.get("image"):
            extra["bench_recorded_image"] = record["image"]
        if target == "up":
            extra["interactive"] = sys.stdin.isatty()
            extra["bench_builder"] = False
        if target in ("up", "sync"):
            with tempfile.TemporaryDirectory(prefix="benchmark-snapshot-") as workspace:
                try:
                    return playbook(target, native, name, bench_sync_workspace=workspace, **extra)
                except (subprocess.CalledProcessError, KeyboardInterrupt) as error:
                    if target == "up" and ANSIBLE_PREVIEW.isdisjoint(native):
                        if new_session and isinstance(error, subprocess.CalledProcessError):
                            handle_image_defect(name)
                        report_interrupted_setup(name)
                    raise
        playbook(target, native, name, **extra)


if __name__ == "__main__":
    try:
        sys.exit(run(sys.argv[1], sys.argv[2:]))
    except subprocess.CalledProcessError as error:
        sys.exit(error.returncode)
    except (SessionError, ImageError, maintenance.MaintenanceError, ValueError, OSError) as error:
        report(str(error))
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
