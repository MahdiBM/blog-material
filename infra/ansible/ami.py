import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

if __package__:
    from .config import CONFIG_NAME, read_config
else:
    from config import CONFIG_NAME, read_config


INFRA = Path(__file__).resolve().parent.parent
PROJECT = "mahdibm-materials"
SOURCE_URL = "https://github.com/MahdiBM/blog-material"
BUILDER_VOLUME_GIB = 16
ARCHITECTURES = {"x86_64": ("amd64", "uefi-preferred", "x86"), "arm64": ("arm64", "uefi", "arm")}
SWIFT_ROLE_DEFAULTS = "ansible/roles/install_swift/defaults/main.yml"
SWIFT_PIN_KEYS = {"swift_version": "install_swift__version", "swiftly_version": "install_swift__swiftly_version",
                  "swiftly_sha256": "install_swift__swiftly_sha256"}
CAPTURE_TAGS = {"Project": PROJECT, "ManagedBy": "ami-bootstrap", f"{PROJECT}-purpose": "image",
                f"{PROJECT}-costs": "bootstrap", f"{PROJECT}-session-costs": "bootstrap"}
BUILDER_TAGS = {"Project": PROJECT, "ManagedBy": "terraform", f"{PROJECT}-purpose": "builder",
                f"{PROJECT}-costs": "session"}
IMAGE_FLAGS = ("--include-deprecated", "--include-disabled")
UNCAPTURED_PHASES = ("planned", "cleaned", "rejected")
BACKOFF = (0, 2, 4, 8, 15, 25, 40, 60, 60, 60, 60, 60)
CAPTURE_BACKOFF = BACKOFF + (60,) * 14
BAKED_FILES = (
    "roles/prepare_machine/handlers/main.yml",
    "roles/prepare_machine/tasks/provision.yml",
    "roles/prepare_machine/tasks/reboot.yml",
    "roles/prepare_machine/tasks/kernel.yml",
    "roles/prepare_machine/tasks/verify.yml",
    "roles/prepare_machine/tasks/sanitize.yml",
    "roles/prepare_machine/files/sanitize-image.sh",
    "roles/benchmark_tools/tasks/install.yml",
    "roles/benchmark_tools/tasks/verify.yml",
    "roles/benchmark_tools/files/reserve-benchmark-cpus.sh",
    "roles/benchmark_tools/files/run-with-priority.sh",
    "roles/benchmark_tools/files/set-perf-mode.sh",
    "roles/install_swift/tasks/install-swiftly.yml",
    "roles/install_swift/tasks/install-toolchains.yml",
    "roles/install_swift/tasks/verify-toolchain.yml",
    "roles/install_swift/tasks/configure.yml",
    "roles/install_swift/files/prefetch-swift.sh",
    "roles/install_swift/tasks/read-installed.yml",
    "roles/install_swift/tasks/probe-toolchain.yml",
    "roles/install_swift/files/probe-toolchain.sh",
    "roles/install_swift/tasks/finalize.yml",
)
ROLE_SESSION_TASKS = {
    "prepare_machine": {"hostname.yml"},
    "benchmark_tools": {"session.yml"},
    "install_swift": {"advisory.yml", "extras.yml", "stop-warmup.yml", "verify-prepared.yml"},
}


class ImageError(Exception):
    pass


class AwsError(ImageError):
    def __init__(self, action, account, region, detail):
        match = re.search(r"^(?:aws: \[ERROR\]: )?An error occurred \(([A-Za-z0-9.]+)\) when calling ",
                          detail, re.MULTILINE)
        self.code = match.group(1) if match else None
        super().__init__(f"AWS {action} failed in account {account}, region {region}.\n{detail}")


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def release(infra):
    try:
        return read_config(infra / CONFIG_NAME, require_email=False, initialize=False)["ubuntu_release"]
    except (OSError, ValueError) as error:
        raise ImageError(f"Cannot read the Ubuntu release from {infra / CONFIG_NAME}.\n{error}") from error


def read_yaml(path, shape):
    try:
        from yaml import YAMLError, safe_load
    except ImportError as error:
        raise ImageError("Cannot read the AMI setup files. Run `make install` to install the Ansible dependencies.") from error
    try:
        values = safe_load(path.read_text())
        if isinstance(values, shape):
            return values
    except (OSError, YAMLError) as error:
        raise ImageError(f"Cannot read the AMI setup file at {path}.\n{error}") from error
    raise ImageError(f"The AMI setup file at {path} has an unexpected YAML structure.")


def swift_pins(defaults, arch):
    pins = {name: defaults.get(key) for name, key in SWIFT_PIN_KEYS.items()}
    for name in ("swift_version", "swiftly_version"):
        version = pins[name]
        if not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
            raise ImageError(f"Set {SWIFT_PIN_KEYS[name]} to an exact release version in {SWIFT_ROLE_DEFAULTS}.")
    checksums = pins["swiftly_sha256"]
    if (not isinstance(checksums, dict) or checksums.keys() != ARCHITECTURES.keys()
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) for value in checksums.values())):
        raise ImageError(f"Set {SWIFT_PIN_KEYS['swiftly_sha256']} to lowercase SHA-256 checksums for x86_64 and arm64 "
                         f"in {SWIFT_ROLE_DEFAULTS}.")
    return {**pins, "swiftly_sha256": checksums[arch]}


def fingerprints(infra, arch, *, defaults=None):
    swift = read_yaml(infra / SWIFT_ROLE_DEFAULTS, dict) if defaults is None else defaults
    pins = swift_pins(swift, arch)
    swift = {key: value for key, value in swift.items() if key != "install_swift__user" and key not in SWIFT_PIN_KEYS.values()}
    ansible = infra / "ansible"
    prepare = read_yaml(ansible / "roles/prepare_machine/defaults/main.yml", dict)
    prepare.pop("prepare_machine_hostname", None)
    try:
        components = {path: digest((ansible / path).read_bytes()) for path in BAKED_FILES}
        for role, session_tasks in ROLE_SESSION_TASKS.items():
            path = f"roles/{role}/tasks/main.yml"
            tasks = read_yaml(ansible / path, list)
            baked = [task for task in tasks if task.get("ansible.builtin.import_tasks") not in session_tasks]
            components[path] = digest(json_bytes(baked))
        [setup] = read_yaml(ansible / "playbooks/setup.yml", list)
        users = {name: value for role in setup["roles"] for name, value in role.get("vars", {}).items()
                 if name in ("prepare_machine_benchmark_user", "install_swift__user")}
        builder_tasks = [task for task in setup["post_tasks"] if task.get("when") == "bench_builder"]
        if len(users) != 2 or not any(task.get("ansible.builtin.include_role", {}).get("tasks_from") == "sanitize.yml"
                                     for task in builder_tasks):
            raise ValueError("The setup playbook is missing the builder's user settings or cleanup task.")
        components["playbooks/setup.yml"] = digest(json_bytes({"users": users, "builder_tasks": builder_tasks}))
        components.update({
            "prepare_machine defaults": digest(json_bytes(prepare)),
            "install_swift defaults": digest(json_bytes(swift)),
            "Swift pins": digest(json_bytes(pins)),
            "image layout": digest(json_bytes({
                "architecture": arch, "boot_mode": ARCHITECTURES[arch][1], "ubuntu_release": release(infra),
                "root_volume_size_gib": BUILDER_VOLUME_GIB, "encrypted": True, "volume_type": "gp3",
            })),
        })
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise ImageError(f"Cannot verify the AMI setup files for {arch}.\n{error}") from error
    return {"hash": digest(json_bytes(components)), "components": components,
            "root_volume_size_gib": BUILDER_VOLUME_GIB, **pins}


def tags(resource):
    items = resource.get("Tags", [])
    values = {tag["Key"]: tag["Value"] for tag in items}
    if len(values) != len(items):
        raise ImageError("AWS returned conflicting resource tags. Check the resource ownership in EC2.")
    return values


def owns_tags(resource, expected):
    actual = tags(resource)
    return all(actual.get(key) == value for key, value in expected.items())


def filters_for(expected):
    return [f"Name=tag:{key},Values={value}" for key, value in expected.items()]


def resource_id(value, prefix):
    return isinstance(value, str) and re.fullmatch(rf"{prefix}-(?:[0-9a-f]{{8}}|[0-9a-f]{{17}})", value) is not None


def wait(delay, cancel):
    if cancel is None:
        if delay:
            time.sleep(delay)
    elif cancel.wait(delay):
        raise KeyboardInterrupt


def builder_name(arch, build_id):
    return f"ami-builder-{ARCHITECTURES[arch][2]}-{build_id}"


def image_name(entry):
    return f"{PROJECT}-ami-{ARCHITECTURES[entry['architecture']][2]}-{entry['build_id']}"


def root_device(image):
    mappings = image.get("BlockDeviceMappings", [])
    [root] = [item["Ebs"] for item in mappings if item.get("Ebs") and item.get("DeviceName") == image.get("RootDeviceName")]
    return root


def boot_mode(image):
    return image.get("BootMode") or ("uefi" if image["Architecture"] == "arm64" else "legacy-bios")


def deprecated(image):
    value = image.get("DeprecationTime")
    return value is not None and datetime.fromisoformat(value.replace("Z", "+00:00")) <= datetime.now(timezone.utc)


def setup_change(entry, origin, inputs):
    if entry["source"]["id"] != origin["id"]:
        return f"The Canonical source AMI changed from {entry['source']['id']} to {origin['id']}."
    if entry["inputs"]["hash"] != inputs["hash"]:
        before, after = entry["inputs"]["components"], inputs["components"]
        changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
        details = f" ({', '.join(changed)})" if changed else ""
        return f"The {entry['architecture']} setup inputs changed{details}."
    return None


class Images:
    def __init__(self, account, region, profile=None, *, infra=None):
        if not re.fullmatch(r"[0-9]{12}", account) or not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", region):
            raise ImageError(f"The AWS account ({account}) or region ({region}) is invalid.")
        self.account = account
        self.region = region
        self.profile = profile
        self.infra = INFRA if infra is None else Path(infra)
        self.directory = self.infra / ".amis" / account
        self.record = self.directory / f"{region}.json"

    def aws(self, service, action, *args, mutation=False):
        if not self.profile:
            raise ImageError("Select an AWS profile before managing AMIs.")
        env = {**os.environ, "AWS_PAGER": "", "AWS_CLI_AUTO_PROMPT": "off", "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true",
               "AWS_CLI_ERROR_FORMAT": "legacy"}
        if mutation:
            env["AWS_MAX_ATTEMPTS"] = "1"
        command = ["aws", service, action, "--profile", self.profile, "--region", self.region, "--output", "json", *args]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=60, env=env)
            if result.returncode:
                raise AwsError(action, self.account, self.region, result.stderr.strip() or f"exit status {result.returncode}")
            value = json.loads(result.stdout) if result.stdout.strip() else {}
            if not isinstance(value, dict) or value.get("NextToken"):
                raise ValueError("incomplete JSON response")
            return value
        except (OSError, subprocess.TimeoutExpired, ValueError) as error:
            raise AwsError(action, self.account, self.region, str(error)) from error

    def verify_account(self):
        if self.aws("sts", "get-caller-identity").get("Account") != self.account:
            raise ImageError(f"AWS profile {self.profile!r} is signed in to a different account. "
                             f"Sign in to account {self.account} to manage AMIs in {self.region}.")

    def private(self, path, *, directory=False):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if info.st_uid != os.getuid() or info.st_mode & 0o077 or not expected(info.st_mode):
            kind = "directory" if directory else "file"
            raise ImageError(f"Cannot use the AMI state at {path}. Use a private {kind} owned by the current user. "
                             "Symbolic links are unsupported.")

    def check_state_path(self):
        self.private(self.directory.parent, directory=True)
        self.private(self.directory, directory=True)
        self.private(self.record)

    def state(self):
        self.check_state_path()
        try:
            value = json.loads(self.record.read_bytes())
            if value.get("version") not in (1, 2) or (value.get("account"), value.get("region")) != (self.account, self.region):
                raise ValueError
            if value["version"] == 1:
                pending = value["pending"]
                value["pending"] = {} if pending is None else {pending["architecture"]: pending}
                value["version"] = 2
            self.validate_state(value)
            return value
        except FileNotFoundError:
            return {"version": 2, "account": self.account, "region": self.region,
                    "active": {}, "pending": {}, "retiring": {}, "defects": {}}
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
            raise ImageError(f"Cannot read the AMI record at {self.record}. Restore a valid record for "
                             f"account {self.account} and region {self.region} before retrying.") from error

    def validate_state(self, value):
        active, pending, retiring, defects = (value[key] for key in ("active", "pending", "retiring", "defects"))
        if not all(isinstance(group, dict) for group in (active, pending, retiring, defects)):
            raise ValueError
        entries = [*active.values(), *pending.values(), *retiring.values()]
        for entry in entries:
            arch = entry["architecture"]
            build_id = entry["build_id"]
            if (arch not in ARCHITECTURES or not re.fullmatch(r"[0-9a-f]{12}", build_id)
                    or entry["workspace"] not in (builder_name(arch, build_id), f"ami-{ARCHITECTURES[arch][2]}-{build_id}")
                    or not resource_id(entry["source"]["id"], "ami")
                    or entry["source"]["boot_mode"] != ARCHITECTURES[arch][1]
                    or not isinstance(entry["inputs"]["components"], dict)
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["inputs"]["hash"])):
                raise ValueError
            for key, prefix in (("image_id", "ami"), ("snapshot_id", "snap"), ("instance_id", "i")):
                if entry[key] is not None and not resource_id(entry[key], prefix):
                    raise ValueError
        if any(arch != entry["architecture"] or not entry["image_id"] or not entry["snapshot_id"]
               for arch, entry in active.items()):
            raise ValueError
        if any(image_id != entry["image_id"] for image_id, entry in retiring.items()):
            raise ValueError
        if any(arch != entry["architecture"] or entry["phase"] not in (*UNCAPTURED_PHASES, "creating", "candidate", "discarding")
               for arch, entry in pending.items()):
            raise ValueError
        for key in ("build_id", "instance_id", "image_id", "snapshot_id"):
            identifiers = [entry[key] for entry in entries if entry[key] is not None]
            if len(set(identifiers)) != len(identifiers):
                raise ImageError(f"A {key.replace('_', ' ')} belongs to multiple AMI records in {self.region}. "
                                 "Check the local AMI records before continuing.")

    @contextmanager
    def edit(self):
        self.check_state_path()
        try:
            self.directory.parent.mkdir(mode=0o700, exist_ok=True)
            self.directory.mkdir(mode=0o700, exist_ok=True)
            lock = self.record.with_suffix(".lock")
            self.private(lock)
            with os.fdopen(os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_WRONLY, 0o600), "w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                value = self.state()
                yield value
                self.validate_state(value)
                with tempfile.NamedTemporaryFile(dir=self.directory, prefix=".ami-", delete=False) as temp:
                    path = Path(temp.name)
                    try:
                        temp.write(json_bytes(value) + b"\n")
                        temp.flush()
                        os.fsync(temp.fileno())
                        os.replace(path, self.record)
                    finally:
                        path.unlink(missing_ok=True)
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
            raise ImageError(f"Cannot update the AMI record at {self.record}.\n{error}") from error

    def canonical(self, arch):
        ubuntu_arch, preferred_boot, _ = ARCHITECTURES[arch]
        ubuntu_release = release(self.infra)
        name = f"/aws/service/canonical/ubuntu/server/{ubuntu_release}/stable/current/{ubuntu_arch}/hvm/ebs-gp3/ami-id"
        response = self.aws("ssm", "get-parameter", "--name", name)
        image_id = response.get("Parameter", {}).get("Value")
        if not resource_id(image_id, "ami"):
            raise ImageError(f"Canonical's Ubuntu {ubuntu_release} AMI parameter for {arch} returned "
                             f"an invalid ID in {self.region}.")
        image = self.image(image_id)
        canonical_owner = ("837727238323" if self.region.startswith("cn-") else
                           "513442679011" if self.region.startswith("us-gov-") else "099720109477")
        try:
            minimum = root_device(image)["VolumeSize"]
            if (image["OwnerId"] == canonical_owner and image["Architecture"] == arch
                    and image["State"] == "available" and image["Public"] is True and not deprecated(image)
                    and image["VirtualizationType"] == "hvm" and image["RootDeviceType"] == "ebs"
                    and boot_mode(image) == preferred_boot and type(minimum) is int and 0 < minimum <= BUILDER_VOLUME_GIB):
                return {"id": image_id, "boot_mode": preferred_boot, "root_volume_size_gib": minimum}
        except (AttributeError, TypeError, KeyError, ValueError):
            pass
        raise ImageError(f"Cannot verify Canonical's {arch} AMI {image_id} in {self.region}. "
                         "Check the owner, architecture, availability, boot mode and root disk size.")

    def read_resource(self, kind, identifier):
        collection, option, key, absent, flags = {
            "image": ("Images", "--image-ids", "ImageId", "InvalidAMIID.NotFound", IMAGE_FLAGS),
            "snapshot": ("Snapshots", "--snapshot-ids", "SnapshotId", "InvalidSnapshot.NotFound", ()),
        }[kind]
        try:
            resources = self.aws("ec2", f"describe-{kind}s", option, identifier, *flags)[collection]
        except AwsError as error:
            if error.code == absent:
                return None
            raise
        if not resources:
            return None
        if len(resources) != 1 or resources[0].get(key) != identifier:
            raise ImageError(f"AWS returned conflicting metadata for {identifier} in {self.region}.")
        return resources[0]

    def image(self, identifier):
        image = self.read_resource("image", identifier)
        return image if image and image.get("State") != "deregistered" else None

    def snapshot(self, identifier):
        return self.read_resource("snapshot", identifier)

    def capture_tags(self, entry):
        return {
            **CAPTURE_TAGS,
            f"{PROJECT}-build-id": entry["build_id"],
            f"{PROJECT}-architecture": entry["architecture"],
            f"{PROJECT}-source": entry["source"]["id"],
            f"{PROJECT}-fingerprint": entry["inputs"]["hash"],
        }

    def verify_metadata(self, entry, image, snapshot):
        self.verify_image(entry, image)
        self.verify_snapshot(entry, snapshot)

    def verify_image(self, entry, image):
        if image is not None:
            volume_size = entry["inputs"].get("root_volume_size_gib", 20)
            try:
                if (image["OwnerId"] != self.account or not owns_tags(image, self.capture_tags(entry))
                        or image["Name"] != image_name(entry)
                        or image["SourceImageId"] != entry["source"]["id"] or image["SourceImageRegion"] != self.region
                        or image["Architecture"] != entry["architecture"] or boot_mode(image) != entry["source"]["boot_mode"]
                        or image["RootDeviceType"] != "ebs" or image["VirtualizationType"] != "hvm"):
                    raise ValueError
                devices = [item for item in image.get("BlockDeviceMappings", []) if "Ebs" in item]
                failed_capture = entry["phase"] in ("creating", "candidate", "discarding") and image.get("State") in ("failed", "error")
                if devices or not failed_capture:
                    root = root_device(image)
                    if len(devices) != 1 or root["SnapshotId"] != entry["snapshot_id"] or root["VolumeSize"] != volume_size:
                        raise ValueError
            except (KeyError, TypeError, ValueError) as error:
                raise ImageError(f"Cannot verify the owner or image metadata for {image.get('ImageId')} "
                                 f"in {self.region}. Compare the AWS details with the local record for "
                                 f"build {entry['build_id']} before making changes.") from error
            permissions = self.aws("ec2", "describe-image-attribute", "--image-id", image["ImageId"],
                                   "--attribute", "launchPermission").get("LaunchPermissions")
            if image.get("Public") is not False or permissions != []:
                raise ImageError(f"Image {image['ImageId']} in {self.region} has external or unverified launch permissions.")

    def verify_snapshot(self, entry, snapshot):
        if snapshot is not None:
            volume_size = entry["inputs"].get("root_volume_size_gib", 20)
            if (snapshot.get("OwnerId") != self.account or not owns_tags(snapshot, self.capture_tags(entry))
                    or snapshot.get("VolumeSize") != volume_size or snapshot.get("Encrypted") is not True):
                raise ImageError(f"Cannot verify the owner or metadata for snapshot {snapshot.get('SnapshotId')} "
                                 f"in {self.region}. Compare the AWS details with the local record for "
                                 f"build {entry['build_id']} before making changes.")
            permissions = self.aws("ec2", "describe-snapshot-attribute", "--snapshot-id", snapshot["SnapshotId"],
                                   "--attribute", "createVolumePermission").get("CreateVolumePermissions")
            if permissions != []:
                raise ImageError(f"Snapshot {snapshot['SnapshotId']} in {self.region} has external or unverified permissions.")

    def inventory(self, value, *, require_builder_gone=None, cancel=None, pool=None):
        build_tag = f"{PROJECT}-build-id"
        builder_scope = {"Project": PROJECT}
        scope = {key: CAPTURE_TAGS[key] for key in ("Project", f"{PROJECT}-purpose")}
        pending = {arch: dict(entry) for arch, entry in value["pending"].items()}
        entries = [*value["active"].values(), *value["retiring"].values()]
        target = None if require_builder_gone is None else pending[require_builder_gone]
        if target is None:
            builder_scope[f"{PROJECT}-purpose"] = "builder"
        else:
            scope[build_tag] = target["build_id"]
            target_tags = {build_tag: target["build_id"], f"{PROJECT}-session-costs": target["workspace"]}
            entries.extend(entry for arch, entry in pending.items() if arch != require_builder_gone)
            pending = {require_builder_gone: target}
        requests = (
            ("ec2", "describe-images", "--owners", "self", *IMAGE_FLAGS, "--filters", *filters_for(scope)),
            ("ec2", "describe-snapshots", "--owner-ids", "self", "--filters", *filters_for(scope)),
            ("ec2", "describe-instances", "--filters", *filters_for(builder_scope),
             "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down"),
        )
        if pool is not None and require_builder_gone is None and cancel is None:
            responses = pool.map(lambda request: self.aws(*request), requests)
        else:
            responses = []
            for request in requests:
                wait(0, cancel)
                responses.append(self.aws(*request))
        images, snapshots, builders = responses
        attempts = {entry["build_id"]: entry for entry in pending.values()}
        live = {}
        seen = set()
        for reservation in builders["Reservations"]:
            for builder in reservation["Instances"]:
                instance_id = builder["InstanceId"]
                if target and instance_id != target["instance_id"] and not any(
                    (tag["Key"], tag["Value"]) in target_tags.items() for tag in builder.get("Tags", [])
                ):
                    continue
                entry = attempts.get(tags(builder).get(build_tag))
                if (entry is None or not self.matches_builder(entry, reservation.get("OwnerId"), builder)
                        or not resource_id(instance_id, "i")):
                    raise ImageError(f"Builder {instance_id} in account {self.account}, region {self.region}, "
                                     "is active without a matching local build record. Run `make status` to inspect it.")
                arch = entry["architecture"]
                if arch in live or instance_id in seen:
                    raise ImageError(f"Conflicting active builders match build {entry['build_id']} ({instance_id}). "
                                     "Run `make status` to inspect them.")
                live[arch] = instance_id
                seen.add(instance_id)
                entry["instance_id"] = instance_id
        if require_builder_gone is not None:
            entry = pending[require_builder_gone]
            builder = None
            if entry["instance_id"] and require_builder_gone not in live:
                wait(0, cancel)
                builder = self.builder_state(entry, allow_absent=True)
            if require_builder_gone in live or (builder and builder["State"]["Name"] != "terminated"):
                raise ImageError(f"Builder {entry['instance_id']} is still present. Billing may continue. "
                                 f"Verify the workspace and run `make down ARGS='--name {entry['workspace']}'` before recovery.")
        found = []
        for items, key, aws_key, prefix, read in (
            ([item for item in images["Images"] if item.get("State") != "deregistered"], "image_id", "ImageId", "ami", self.image),
            (snapshots["Snapshots"], "snapshot_id", "SnapshotId", "snap", self.snapshot),
        ):
            by_id = {item[aws_key]: item for item in items}
            if len(by_id) != len(items) or any(not resource_id(identifier, prefix) for identifier in by_id):
                raise ImageError(f"AWS returned invalid or conflicting {key.removesuffix('_id')} IDs in {self.region}.")
            found.append(by_id)
            recorded = {entry[key] for entry in entries if entry[key]}
            known = set(recorded) if require_builder_gone is None else set()
            for entry in pending.values():
                matching = {identifier for identifier, item in by_id.items()
                            if tags(item).get(build_tag) == entry["build_id"]}
                if entry[key]:
                    matching.add(entry[key])
                if conflict := matching & (recorded | known):
                    raise ImageError(f"Pending build {entry['build_id']} refers to a resource in another AMI record "
                                     f"({', '.join(sorted(conflict))}). Check the local AMI records before recovery.")
                if len(matching) > 1 or (matching and entry["phase"] == "discarding" and not entry[key]):
                    raise ImageError(f"Conflicting {key.removesuffix('_id')} IDs for build {entry['build_id']} "
                                     f"({', '.join(sorted(matching))}). Check the AWS resources against the local AMI record.")
                if matching:
                    entry[key] = next(iter(matching))
                    known.add(entry[key])
            if extra := by_id.keys() - known:
                raise ImageError(f"Unrecorded AMI resources in account {self.account}, region {self.region} "
                                 f"({', '.join(sorted(extra))}). Restore the matching local AMI record "
                                 "or verify who owns these resources before continuing.")
            for identifier in known - by_id.keys():
                wait(0, cancel)
                if item := read(identifier):
                    by_id[identifier] = item
            for entry in pending.values():
                item = by_id.get(entry[key])
                if item and (item.get("OwnerId") != self.account or not owns_tags(item, self.capture_tags(entry))):
                    raise ImageError(f"Check the ownership tags on {entry[key]} before recovering build {entry['build_id']}.")
        self.validate_state({**value, "pending": {**value["pending"], **pending}})
        return *found, pending

    def discard_reason(self, entry, image, snapshot):
        if not image or (entry["snapshot_id"] and not snapshot):
            return None
        state = image.get("State")
        if state not in ("available", "failed", "error") or (snapshot and snapshot.get("State") not in ("completed", "error")):
            return None
        if state == "available" and not snapshot:
            return None
        self.verify_metadata(entry, image, snapshot)
        if state in ("failed", "error"):
            return f"AWS reports that AMI {image['ImageId']} is in the {state} state."
        if snapshot["State"] == "error":
            return f"AWS reports that snapshot {snapshot['SnapshotId']} failed."
        arch = entry["architecture"]
        return setup_change(entry, self.canonical(arch), fingerprints(self.infra, arch))

    def plan(self, *, destroy=False):
        value = self.state()
        pool = ThreadPoolExecutor(max_workers=4)
        try:
            return self._plan(value, destroy, pool)
        finally:
            pool.shutdown(cancel_futures=True)

    def _plan(self, value, destroy, pool):
        images, snapshots, pending = self.inventory(value, pool=pool)
        plan = {"destroy": destroy, "build": [], "delete": [], "sources": {}, "inputs": {}, "origins": {},
                "reasons": [], "pending": pending, "snapshots": sorted(snapshots), "retained_snapshot_bytes": {},
                "active": {arch: entry["image_id"] for arch, entry in value["active"].items()},
                "root_volume_size_gib": BUILDER_VOLUME_GIB}
        for arch in ARCHITECTURES:
            if entry := pending.get(arch):
                entry.pop("discard_reason", None)
                reason = None
                if not destroy and entry["phase"] in ("creating", "candidate"):
                    reason = self.discard_reason(entry, images.get(entry["image_id"]), snapshots.get(entry["snapshot_id"]))
                if reason:
                    entry["discard_reason"] = reason
                plan["reasons"].append(f"Build {entry['build_id']} ({entry['workspace']}) is unfinished "
                                       f"(stage {entry['phase']}).")
        if pending:
            return plan
        checks = []
        for entry in (*value["active"].values(), *value["retiring"].values()):
            checks.append(pool.submit(self.verify_image, entry, images.get(entry["image_id"])))
            checks.append(pool.submit(self.verify_snapshot, entry, snapshots.get(entry["snapshot_id"])))
        for check in checks:
            check.result()
        plan["delete"].extend(sorted(value["retiring"]))
        if destroy:
            plan["delete"].extend(sorted(plan["active"].values()))
            return plan
        defaults = read_yaml(self.infra / SWIFT_ROLE_DEFAULTS, dict)
        plan["inputs"] = {arch: fingerprints(self.infra, arch, defaults=defaults) for arch in ARCHITECTURES}
        for arch, origin in zip(ARCHITECTURES, pool.map(self.canonical, ARCHITECTURES), strict=True):
            inputs = plan["inputs"][arch]
            plan["origins"][arch] = origin
            plan["sources"][arch] = origin["id"]
            entry = value["active"].get(arch)
            reason = self.build_reason(entry, value, images, snapshots, origin, inputs)
            if reason:
                plan["build"].append(arch)
                plan["reasons"].append(f"{arch} · {reason}")
                if entry:
                    plan["delete"].append(entry["image_id"])
            else:
                size = snapshots[entry["snapshot_id"]].get("FullSnapshotSizeInBytes")
                if type(size) is int and size > 0:
                    plan["retained_snapshot_bytes"][arch] = size
        return plan

    def build_reason(self, entry, value, images, snapshots, origin, inputs):
        if not entry:
            return "No project AMI is available."
        image_id = entry["image_id"]
        image = images.get(image_id)
        snapshot = snapshots.get(entry["snapshot_id"])
        if image and image.get("State") in ("pending", "transient"):
            raise ImageError(f"AMI {image_id} is still {image['State']} in {self.region}. "
                             "Check its status in EC2 before retrying.")
        if image_id in value["defects"]:
            return f"Setup found a defect in AMI {image_id}. {value['defects'][image_id]}"
        if not image or image.get("State") != "available" or deprecated(image):
            return f"AMI {image_id} is missing, unavailable or deprecated."
        if not snapshot or snapshot.get("State") != "completed":
            return f"AMI {image_id} is missing a completed root snapshot."
        if entry["phase"] != "published":
            raise ImageError(f"The local AMI record does not confirm that {image_id} is ready to use.")
        return setup_change(entry, origin, inputs)

    def select(self, arch):
        if arch not in ARCHITECTURES:
            raise ImageError(f"No benchmark image supports architecture {arch}.")
        plan = self.plan()
        if plan["pending"] or plan["build"] or plan["delete"]:
            detail = "\n".join(plan["reasons"]) or f"Project AMIs still need cleanup ({', '.join(plan['delete'])})."
            raise ImageError(f"Cannot select an AMI in account {self.account}, region {self.region}.\n"
                             f"{detail}\nRun `make bootstrap`, then retry the launch.")
        return self.selection(plan["active"][arch], plan["origins"][arch], plan["inputs"][arch], "ami")

    def selection(self, image_id, origin, inputs, mode, build_id=None):
        return {"id": image_id, "source_id": origin["id"], "mode": mode, "build_id": build_id,
                "swift_version": inputs["swift_version"], "swiftly_version": inputs["swiftly_version"],
                "swiftly_sha256": inputs["swiftly_sha256"],
                "boot_mode": origin["boot_mode"], "root_volume_size_gib": inputs["root_volume_size_gib"]}

    def recheck_inputs(self, arch, origin, inputs):
        if self.canonical(arch) != origin or fingerprints(self.infra, arch) != inputs:
            raise ImageError(f"The Canonical source AMI or {arch} setup inputs changed after preflight. "
                             "Run `make bootstrap` to review the updated plan.")

    def begin(self, plan, attempts):
        build_ids = [attempt["build_id"] for attempt in attempts.values()]
        if (not attempts or attempts.keys() != set(plan["build"]) or any(arch not in ARCHITECTURES for arch in attempts)
                or any(not isinstance(build_id, str) or not re.fullmatch(r"[0-9a-f]{12}", build_id) for build_id in build_ids)
                or len(set(build_ids)) != len(build_ids)):
            raise ImageError("The requested builds do not match the approved AMI plan. "
                             "Run `make bootstrap` to review the current plan.")
        pending, selections = {}, {}
        for arch, attempt in attempts.items():
            build_id, workspace = attempt["build_id"], attempt["workspace"]
            if workspace != builder_name(arch, build_id):
                raise ImageError(f"Invalid workspace {workspace} for AMI build {build_id}.")
            origin, inputs = plan["origins"][arch], plan["inputs"][arch]
            pending[arch] = {
                "architecture": arch, "build_id": build_id, "workspace": workspace,
                "source": origin, "inputs": inputs, "phase": "planned",
                "instance_id": None, "image_id": None, "snapshot_id": None,
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
            selections[arch] = self.selection(origin["id"], origin, inputs, "builder", build_id)
        before = self.state()
        current = self.plan()
        if current["pending"] or current != plan:
            raise ImageError("AMI state changed after preflight. Run `make bootstrap` to review the updated plan.")
        with self.edit() as value:
            if value["pending"] or value != before:
                raise ImageError("AMI state changed after preflight. Run `make bootstrap` to review the updated plan.")
            value["pending"].update(pending)
        return selections

    def cancel_reservations(self, attempts):
        with self.edit() as value:
            for arch, attempt in attempts.items():
                entry = value["pending"].get(arch)
                if (entry and entry["phase"] == "planned" and entry["build_id"] == attempt["build_id"]
                        and entry["workspace"] == attempt["workspace"]
                        and not any(entry[key] for key in ("instance_id", "image_id", "snapshot_id"))):
                    del value["pending"][arch]

    def attempt(self, value, build_id, arch=None):
        entries = value["pending"]
        entry = entries.get(arch) if arch is not None else next((item for item in entries.values() if item["build_id"] == build_id), None)
        if not entry or entry["build_id"] != build_id:
            raise ImageError(f"No pending build matches {build_id} in account {self.account}, region {self.region}.")
        return entry

    def require_builder_instance(self, entry, instance_id):
        if not resource_id(instance_id, "i") or entry["instance_id"] not in (None, instance_id):
            raise ImageError(f"Instance {instance_id} does not match the builder record for {entry['build_id']}.")

    def update(self, build_id, *, expected=None, cancel=None, **info):
        with self.edit() as value:
            wait(0, cancel)
            entry = self.attempt(value, build_id)
            if expected is not None and entry != expected:
                raise ImageError(f"The record for build {build_id} changed. Run `make bootstrap` to review it.")
            entry.update(info)
        return entry

    def builder_tags(self, entry):
        return {**BUILDER_TAGS, f"{PROJECT}-build-id": entry["build_id"], f"{PROJECT}-session-costs": entry["workspace"]}

    def matches_builder(self, entry, owner, builder):
        return (owner == self.account and entry["instance_id"] in (None, builder.get("InstanceId"))
                and owns_tags(builder, self.builder_tags(entry)) and builder.get("ImageId") == entry["source"]["id"]
                and builder.get("Architecture") == entry["architecture"])

    def builder_state(self, entry, *, allow_absent=False):
        instance_id = entry["instance_id"]
        try:
            reservations = self.aws("ec2", "describe-instances", "--instance-ids", instance_id)["Reservations"]
        except AwsError as error:
            if allow_absent and error.code == "InvalidInstanceID.NotFound":
                return None
            raise
        matches = [(reservation.get("OwnerId"), instance) for reservation in reservations
                   for instance in reservation.get("Instances", [])]
        if allow_absent and not matches:
            return None
        if len(matches) != 1:
            raise ImageError(f"Could not identify builder {instance_id} in {self.region}.")
        owner, builder = matches[0]
        if not self.matches_builder(entry, owner, builder):
            raise ImageError(f"Builder {instance_id} does not match the local record for "
                             f"build {entry['build_id']} in {self.region}.")
        return builder

    def stop_builder(self, entry, builder, *, cancel=None):
        wait(0, cancel)
        instance_id = entry["instance_id"]
        try:
            root = root_device(builder)
            volume_id = root["VolumeId"]
            [volume] = self.aws("ec2", "describe-volumes", "--volume-ids", volume_id)["Volumes"]
            if (volume["VolumeId"] != volume_id or root["DeleteOnTermination"] is not True
                    or volume["Encrypted"] is not True or volume["Size"] != BUILDER_VOLUME_GIB
                    or volume["VolumeType"] != "gp3" or len(builder["BlockDeviceMappings"]) != 1):
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise ImageError(f"Builder {instance_id} does not have the expected encrypted {BUILDER_VOLUME_GIB} GiB gp3 root disk.") from error
        state = builder["State"]["Name"]
        if state == "running":
            wait(0, cancel)
            self.aws("ec2", "stop-instances", "--instance-ids", instance_id, mutation=True)
        elif state == "stopped":
            return
        elif state != "stopping":
            raise ImageError(f"Builder {instance_id} is {state}. A stopped builder is required for capture.")
        for delay in BACKOFF:
            wait(delay, cancel)
            state = self.builder_state(entry)["State"]["Name"]
            if state == "stopped":
                return
            if state not in ("running", "stopping"):
                break
        raise ImageError(f"Builder {instance_id} did not stop (last state {state}). Run `make status` to inspect it.")

    def create_image_args(self, entry, instance_id):
        tag_list = [{"Key": key, "Value": val} for key, val in self.capture_tags(entry).items()]
        tag_list.append({"Key": "source", "Value": SOURCE_URL})
        tag_specifications = [{"ResourceType": kind, "Tags": tag_list} for kind in ("image", "snapshot")]
        return ("--instance-id", instance_id, "--name", image_name(entry), "--no-reboot",
                "--tag-specifications", json.dumps(tag_specifications))

    def dry_run(self, action, permissions, *args):
        context = f"{permissions} with AWS profile {self.profile!r} in account {self.account}, region {self.region}"
        try:
            self.aws("ec2", action, *args, "--dry-run")
        except AwsError as error:
            if error.code == "DryRunOperation":
                return
            raise ImageError(f"Cannot verify {context}. Check the profile's login and IAM permissions.\n{error}") from error
        raise ImageError(f"Cannot verify {context}. AWS returned an unexpected success for {action} --dry-run. "
                         "Check the AWS CLI configuration and builder state before retrying.")

    def check_builder_permissions(self, arch, build_id, instance_id):
        entry = self.attempt(self.state(), build_id, arch)
        self.require_builder_instance(entry, instance_id)
        self.verify_account()
        self.builder_state({**entry, "instance_id": instance_id})
        self.dry_run("stop-instances", "ec2:StopInstances", "--instance-ids", instance_id)
        self.dry_run("create-image", "ec2:CreateImage and ec2:CreateTags on the AMI and snapshots",
                     *self.create_image_args(entry, instance_id))

    def capture(self, arch, plan, build_id, instance_id, *, cancel=None, progress=None):
        wait(0, cancel)
        entry = self.attempt(self.state(), build_id, arch)
        if entry["source"] != plan["origins"][arch] or entry["inputs"] != plan["inputs"][arch]:
            raise ImageError(f"AMI build {build_id} no longer matches the approved plan. Run `make bootstrap` to review it.")
        self.require_builder_instance(entry, instance_id)
        self.verify_account()
        if entry["phase"] in ("creating", "candidate"):
            return self.await_candidate(entry, cancel=cancel, progress=progress)
        if entry["phase"] not in ("planned", "cleaned"):
            raise ImageError(f"Cannot capture an AMI from build {build_id} at stage {entry['phase']}. "
                             "Run `make bootstrap` to review the interrupted build.")
        self.recheck_inputs(arch, entry["source"], entry["inputs"])
        builder = self.builder_state({**entry, "instance_id": instance_id})
        entry = self.update(build_id, expected=entry, cancel=cancel, phase="cleaned", instance_id=instance_id)
        self.stop_builder(entry, builder, cancel=cancel)
        entry = self.update(build_id, expected=entry, cancel=cancel, phase="creating")
        try:
            wait(0, cancel)
        except KeyboardInterrupt:
            self.update(build_id, expected=entry, phase="cleaned")
            raise
        try:
            created = self.aws("ec2", "create-image", *self.create_image_args(entry, instance_id), mutation=True)
        except AwsError as error:
            if error.code in {"UnauthorizedOperation", "AccessDenied", "AccessDeniedException", "InvalidInstanceID.NotFound",
                              "InvalidParameterValue", "InvalidParameterCombination", "UnsupportedOperation"}:
                self.update(build_id, expected=entry, phase="rejected")
                raise
            try:
                return self.await_candidate(entry, cancel=cancel, progress=progress)
            except ImageError as recovery_error:
                raise ImageError(f"{error}\n{recovery_error}") from error
        if resource_id(created.get("ImageId"), "ami"):
            entry = self.update(build_id, expected=entry, image_id=created["ImageId"])
        return self.await_candidate(entry, cancel=cancel, progress=progress)

    def find_candidate(self, entry):
        matching = self.aws("ec2", "describe-images", "--owners", "self", *IMAGE_FLAGS, "--filters",
                            f"Name=name,Values={image_name(entry)}")["Images"]
        if entry["image_id"]:
            if len(matching) > 1 or any(item["ImageId"] != entry["image_id"] for item in matching):
                raise ImageError(f"Conflicting AMI IDs for build {entry['build_id']}. "
                                 "Check the AMI ownership in EC2 against the local record before making changes.")
            return self.image(entry["image_id"])
        if len(matching) > 1:
            raise ImageError(f"Multiple AMIs match build {entry['build_id']} "
                             f"({', '.join(item['ImageId'] for item in matching)}).")
        return matching[0] if matching else None

    def identify_candidate(self, entry, image, *, cancel=None):
        image_id = image["ImageId"]
        if (not resource_id(image_id, "ami") or image["OwnerId"] != self.account
                or entry["image_id"] not in (None, image_id)
                or image["Name"] != image_name(entry) or not owns_tags(image, self.capture_tags(entry))
                or image.get("SourceImageId") not in (None, entry["source"]["id"])
                or image.get("SourceImageRegion") not in (None, self.region)
                or image["Architecture"] != entry["architecture"]):
            raise ImageError(f"AMI {image_id} does not match the local record for build {entry['build_id']}.")
        try:
            snapshot_id = root_device(image)["SnapshotId"]
        except (KeyError, TypeError, ValueError):
            snapshot_id = entry["snapshot_id"]
        else:
            if not resource_id(snapshot_id, "snap") or entry["snapshot_id"] not in (None, snapshot_id):
                raise ImageError(f"Invalid or conflicting snapshot {snapshot_id} for image {image_id}.")
        if (entry["image_id"], entry["snapshot_id"]) != (image_id, snapshot_id):
            entry = self.update(entry["build_id"], expected=entry, cancel=cancel, image_id=image_id, snapshot_id=snapshot_id)
        return entry

    def await_candidate(self, entry, *, cancel=None, progress=None):
        for delay in CAPTURE_BACKOFF:
            wait(0, cancel)
            if delay >= 60:
                resources = entry["image_id"] or f"build {entry['build_id']}"
                snapshot = None
                if entry["snapshot_id"]:
                    resources += f" · {entry['snapshot_id']}"
                    snapshot = self.snapshot(entry["snapshot_id"])
                    if snapshot and snapshot.get("Progress"):
                        resources += f" ({snapshot['Progress']})"
                wait(0, cancel)
                if progress is None:
                    print(f"  Waiting for AWS to confirm image creation · {resources} · Will check again in {delay}s", flush=True)
                elif snapshot and snapshot.get("Progress"):
                    progress(f"Creating snapshot · {snapshot['Progress']}")
                else:
                    progress(f"Waiting for AWS to confirm image creation · {resources} · Will check again in {delay}s")
            wait(delay, cancel)
            image = self.find_candidate(entry)
            wait(0, cancel)
            if image is None:
                continue
            entry = self.identify_candidate(entry, image, cancel=cancel)
            if image.get("State") in ("pending", "transient"):
                continue
            if image.get("State") != "available":
                raise ImageError(f"AMI {image['ImageId']} is {image.get('State')}. "
                                 f"Run `make bootstrap` to recover build {entry['build_id']}.")
            snapshot = self.snapshot(entry["snapshot_id"]) if entry["snapshot_id"] else None
            wait(0, cancel)
            if snapshot is None or snapshot.get("State") == "pending":
                continue
            try:
                self.verify_metadata(entry, image, snapshot)
            except AwsError as error:
                if error.code not in ("InvalidAMIID.NotFound", "InvalidSnapshot.NotFound"):
                    raise
                continue
            if snapshot.get("State") != "completed" or deprecated(image):
                raise ImageError(f"Image {image['ImageId']} or snapshot {snapshot['SnapshotId']} is unavailable.")
            if entry["phase"] == "candidate":
                wait(0, cancel)
                return entry
            return self.update(entry["build_id"], expected=entry, cancel=cancel, phase="candidate")
        resources = " · ".join(filter(None, (entry["image_id"], entry["snapshot_id"])))
        raise ImageError(f"Timed out waiting for AWS to confirm image creation in {self.region}"
                         f"{' · ' + resources if resources else ''}. AWS may still be creating the image.\n"
                         f"Run `make bootstrap` to check build {entry['build_id']} again.")

    def publish(self, arch, plan, build_id, *, cancel=None, progress=None):
        wait(0, cancel)
        value = self.state()
        entry = self.attempt(value, build_id, arch)
        if entry["phase"] != "candidate":
            raise ImageError(f"AMI build {build_id} is at stage {entry['phase']}. "
                             "Wait for AWS to finish creating the AMI, then run `make bootstrap` to verify it.")
        if plan is not None and (entry["source"] != plan["origins"][arch] or entry["inputs"] != plan["inputs"][arch]):
            raise ImageError(f"AMI build {build_id} no longer matches the approved plan. Run `make bootstrap` to review it.")
        self.verify_account()
        self.inventory(value, require_builder_gone=arch, cancel=cancel)
        entry = self.await_candidate(entry, cancel=cancel, progress=progress)
        wait(0, cancel)
        self.recheck_inputs(arch, entry["source"], entry["inputs"])
        with self.edit() as value:
            wait(0, cancel)
            candidate = self.attempt(value, build_id, arch)
            if candidate != entry:
                raise ImageError(f"The record for build {build_id} changed before publication. Run `make bootstrap` to review it.")
            if previous := value["active"].get(arch):
                value["retiring"][previous["image_id"]] = previous
            value["active"][arch] = {**candidate, "phase": "published"}
            del value["pending"][arch]

    def clear_uncaptured(self, build_id, *, workspace=None):
        value = self.state()
        entry = self.attempt(value, build_id)
        arch = entry["architecture"]
        if workspace and entry["workspace"] != workspace:
            raise ImageError(f"Build {build_id} does not belong to builder `{workspace}`. Check the local AMI records.")
        if entry["phase"] not in UNCAPTURED_PHASES:
            return False
        self.verify_account()
        _, _, pending = self.inventory(value, require_builder_gone=arch)
        if pending[arch]["image_id"] or pending[arch]["snapshot_id"]:
            raise ImageError(f"An AMI or snapshot is associated with build {build_id}. Check the AWS resources before clearing its record.")
        with self.edit() as current:
            if current["pending"].get(arch) != entry:
                raise ImageError(f"The record for build {build_id} changed during cleanup. Run `make bootstrap` to review it.")
            del current["pending"][arch]
        return True

    def recover(self, build_id, *, discard=None):
        if self.clear_uncaptured(build_id):
            return
        value = self.state()
        recorded = self.attempt(value, build_id)
        arch = recorded["architecture"]
        self.verify_account()
        _, _, pending = self.inventory(value, require_builder_gone=arch)
        entry = pending[arch]
        if discard is None:
            if entry["phase"] == "discarding":
                raise ImageError(f"Finish removing the AMI and snapshot for build {build_id} before using another AMI.")
            if entry["phase"] != "candidate":
                self.await_candidate(recorded)
            self.publish(arch, None, build_id)
            return
        if any(discard.get(key) != entry[key] for key in ("architecture", "workspace", "build_id", "phase", "source", "inputs",
                                                          "image_id", "snapshot_id")):
            raise ImageError(f"The pending build {build_id} changed after confirmation. Run `make bootstrap` to review the new IDs.")
        if entry["phase"] != "discarding":
            entry = self.identify_discarded_capture(entry, discard.get("discard_reason"), expected=recorded)
        elif self.attempt(self.state(), build_id, arch) != entry:
            raise ImageError(f"The record for build {build_id} changed before removal. Run `make bootstrap` to review it.")
        self.remove_entry(entry)
        with self.edit() as value:
            if value["pending"].get(arch) != entry:
                raise ImageError(f"The record for build {build_id} changed during removal. Run `make bootstrap` to review it.")
            del value["pending"][arch]

    def identify_discarded_capture(self, entry, reason, *, expected):
        build_id = entry["build_id"]
        for delay in BACKOFF:
            time.sleep(delay)
            image = self.find_candidate(entry)
            if image is None:
                continue
            if image["ImageId"] != entry["image_id"]:
                raise ImageError(f"Found AMI {image['ImageId']} after confirmation. Run `make bootstrap` to review it.")
            if image.get("State") not in ("pending", "transient"):
                break
        else:
            if image is not None:
                raise ImageError(f"AMI {entry['image_id']} is still {image.get('State')}. "
                                 f"Run `make bootstrap` again to recover build {build_id}.")
        snapshots = self.aws("ec2", "describe-snapshots", "--owner-ids", "self", "--filters",
                             *filters_for({"Project": PROJECT, f"{PROJECT}-build-id": build_id}))["Snapshots"]
        if len(snapshots) > 1 or (snapshots and snapshots[0]["SnapshotId"] != entry["snapshot_id"]):
            raise ImageError(f"Conflicting snapshots for AMI build {build_id} "
                             f"({', '.join(item['SnapshotId'] for item in snapshots)}).")
        snapshot = snapshots[0] if snapshots else None
        if (entry["image_id"] and not image) or (entry["snapshot_id"] and not snapshot):
            raise ImageError(f"AWS did not return the confirmed resources for build {build_id}. "
                             "Check the AMI and snapshot in EC2, then run `make bootstrap` again.")
        if snapshot and snapshot.get("State") == "pending":
            raise ImageError(f"Snapshot {snapshot['SnapshotId']} is still pending. "
                             f"Run `make bootstrap` again to recover build {build_id}.")
        if reason and self.discard_reason(entry, image, snapshot) != reason:
            raise ImageError(f"The reason to discard build {build_id} changed. Run `make bootstrap` to verify the AMI.")
        if not reason:
            self.verify_metadata(entry, image, snapshot)
        if snapshot:
            self.check_snapshot_references(entry)
        return self.update(build_id, expected=expected, phase="discarding", image_id=entry["image_id"], snapshot_id=entry["snapshot_id"])

    def retire(self, plan):
        value = self.state()
        current = self.plan(destroy=plan["destroy"])
        if (current["pending"] or current["delete"] != plan["delete"] or current["active"] != plan["active"]
                or current["snapshots"] != plan["snapshots"]):
            raise ImageError("AMI IDs changed after preflight. Run `make bootstrap` to review the updated plan.")
        if current["build"]:
            raise ImageError("Run `make bootstrap` to build the replacement AMIs before removing the outdated ones.")
        if current["delete"]:
            self.verify_account()
        for image_id in current["delete"]:
            entry = value["retiring"].get(image_id)
            if entry is None:
                entry = next((item for item in value["active"].values() if item["image_id"] == image_id), None)
            with self.edit() as updated:
                if entry is None or updated != value:
                    raise ImageError("AMI IDs changed after preflight. Run `make bootstrap` to review the updated plan.")
                updated["retiring"][image_id] = entry
                if updated["active"].get(entry["architecture"]) == entry:
                    del updated["active"][entry["architecture"]]
                value = updated
            self.remove_entry(entry)
            with self.edit() as updated:
                if updated["retiring"].get(image_id) != entry:
                    raise ImageError(f"The record for {image_id} changed during removal. Run `make bootstrap` to review it.")
                del updated["retiring"][image_id]
                updated["defects"].pop(image_id, None)
                del value["retiring"][image_id]
                value["defects"].pop(image_id, None)
        final = self.plan(destroy=plan["destroy"])
        if final["pending"] or final["delete"] or final["build"]:
            raise ImageError(f"AMI maintenance is incomplete in {self.region}. Run `make bootstrap` to review what remains.")
        return final

    def image_references(self, snapshot_id):
        images = self.aws("ec2", "describe-images", "--owners", "self", *IMAGE_FLAGS, "--filters",
                          f"Name=block-device-mapping.snapshot-id,Values={snapshot_id}")["Images"]
        return {item["ImageId"] for item in images if item.get("State") != "deregistered"}

    def check_snapshot_references(self, entry):
        snapshot_id = entry["snapshot_id"]
        if references := self.image_references(snapshot_id) - {entry["image_id"]}:
            raise ImageError(f"Snapshot {snapshot_id} is still referenced by {', '.join(sorted(references))}. "
                             "The snapshot and its AMI record are preserved. Storage charges may continue.")

    def remove_entry(self, entry):
        image_id, snapshot_id = entry["image_id"], entry["snapshot_id"]
        image = self.image(image_id) if image_id else None
        snapshot = self.snapshot(snapshot_id) if snapshot_id else None
        self.verify_metadata(entry, image, snapshot)
        if image and image.get("State") in ("pending", "transient"):
            raise ImageError(f"AMI {image_id} is still {image['State']}. Wait for that state to clear before retrying.")
        if snapshot:
            self.check_snapshot_references(entry)
        if image:
            mapped_snapshot = any(item.get("Ebs", {}).get("SnapshotId") == snapshot_id
                                  for item in image.get("BlockDeviceMappings", []) if snapshot_id)
            delete_with_image = snapshot is not None and mapped_snapshot
            flags = ["--delete-associated-snapshots"] if delete_with_image else []
            result = self.aws("ec2", "deregister-image", "--image-id", image_id, *flags, mutation=True)
            if result.get("Return") is not True:
                raise ImageError(f"AWS did not confirm deregistration of {image_id}. The AMI record is preserved.")
            if delete_with_image:
                deleted = result.get("DeleteSnapshotResults")
                if deleted != [{"SnapshotId": snapshot_id, "ReturnCode": "success"}]:
                    raise ImageError(f"AWS did not confirm deletion of snapshot {snapshot_id}. "
                                     f"The AMI record is preserved. Storage charges may continue.\n{deleted}")
                self.wait_removed(snapshot_id, self.snapshot)
                snapshot = None
            self.wait_removed(image_id, self.image)
        if snapshot:
            if self.image_references(snapshot_id):
                raise ImageError(f"Snapshot {snapshot_id} still has AMI references. Storage charges may continue.")
            self.aws("ec2", "delete-snapshot", "--snapshot-id", snapshot_id, mutation=True)
            self.wait_removed(snapshot_id, self.snapshot)

    def wait_removed(self, identifier, read):
        for delay in BACKOFF:
            time.sleep(delay)
            if read(identifier) is None:
                return
        raise ImageError(f"Could not confirm removal of {identifier} in account {self.account}, region {self.region}. "
                         "The AMI record is preserved. Storage charges may continue.")

    def defect(self, image_id, reason):
        with self.edit() as value:
            if not any(entry["image_id"] == image_id for entry in value["active"].values()):
                raise ImageError(f"Image {image_id} is no longer active in account {self.account}, region {self.region}.")
            value["defects"][image_id] = reason


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("account")
    parser.add_argument("region")
    parser.add_argument("profile")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("ami").add_argument("architecture", choices=ARCHITECTURES)
    permissions = modes.add_parser("check-builder-permissions")
    permissions.add_argument("architecture", choices=ARCHITECTURES)
    permissions.add_argument("build_id")
    permissions.add_argument("instance_id")
    args = parser.parse_args()
    try:
        images = Images(args.account, args.region, args.profile)
        if args.mode == "check-builder-permissions":
            images.check_builder_permissions(args.architecture, args.build_id, args.instance_id)
        else:
            print(json.dumps(images.select(args.architecture)))
        return 0
    except ImageError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
