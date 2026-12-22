import copy
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from yaml import safe_dump

from infra.ansible import ami


ACCOUNT = "123456789012"
REGION = "us-east-2"
X86 = "x86_64"
ARM = "arm64"
SOURCES = {X86: "ami-00000001", ARM: "ami-00000002"}
BUILD_ID = "fadedbed0123"
ARM_BUILD_ID = "eeda00000000"
INSTANCE_ID = f"i-{BUILD_ID.zfill(17)}"
ROOT = "/dev/sda1"


def aws_tags(values):
    return [{"Key": key, "Value": value} for key, value in values.items()]


def filtered(resources, args):
    expected = dict(arg.removeprefix("Name=tag:").split(",Values=", 1) for arg in args if arg.startswith("Name=tag:"))
    return [item for item in resources if ami.owns_tags(item, expected)]


def aws_operation_error(action, code):
    return subprocess.CompletedProcess([], 254, "", f"An error occurred ({code}) when calling the {action} operation")


def metadata(arch, size):
    return {"Architecture": arch, "BootMode": ami.ARCHITECTURES[arch][1], "State": "available",
            "RootDeviceType": "ebs", "RootDeviceName": ROOT, "VirtualizationType": "hvm",
            "BlockDeviceMappings": [{"DeviceName": ROOT, "Ebs": {"VolumeSize": size}}]}


class ImageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.infra = Path(temporary.name) / "infra"
        shutil.copytree(ami.INFRA / "ansible/roles", self.infra / "ansible/roles")
        for path in ("config.json", "ansible/playbooks/setup.yml"):
            target = self.infra / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ami.INFRA / path, target)
        self.defaults_file = self.infra / ami.SWIFT_ROLE_DEFAULTS
        self.defaults = ami.read_yaml(self.defaults_file, dict)
        self.images = ami.Images(ACCOUNT, REGION, "test", infra=self.infra)
        self.sources = dict(SOURCES)
        self.canonical = {identifier: {**metadata(arch, 8), "OwnerId": "099720109477", "Public": True,
                                       "ImageId": identifier} for arch, identifier in self.sources.items()}
        self.owned_images = {}
        self.snapshots = {}
        self.builders = {}
        self.grants = {}
        self.extra_references = set()
        self.mutations = []
        self.capture_calls = []
        self.source_reads = []
        self.snapshot_failure = False
        self.lost_replies = set()
        self.capture_states = {}
        self.capture_errors = {}
        self.before_create = {}
        self.capture_index = 100
        self.aws_lock = threading.RLock()
        self.enterContext(patch.object(self.images, "aws", side_effect=self.aws))
        self.enterContext(patch.object(ami, "BACKOFF", (0, 0)))
        self.enterContext(patch.object(ami, "CAPTURE_BACKOFF", (0, 0)))

    def aws(self, service, action, *args, mutation=False):
        if action == "create-image" and args[1] in self.before_create:
            self.before_create[args[1]]()
        with self.aws_lock:
            return copy.deepcopy(self.aws_response(service, action, *args, mutation=mutation))

    def aws_response(self, service, action, *args, mutation=False):
        if mutation:
            self.mutations.append(action)
        if (service, action) == ("sts", "get-caller-identity"):
            return {"Account": ACCOUNT}
        if (service, action) == ("ssm", "get-parameter"):
            arch = X86 if "/amd64/" in args[1] else ARM
            self.source_reads.append(arch)
            return {"Parameter": {"Value": self.sources[arch]}}
        if action == "describe-images":
            if "--image-ids" in args:
                image_id = args[args.index("--image-ids") + 1]
                image = self.canonical.get(image_id) or self.owned_images.get(image_id)
                return {"Images": [image] if image else []}
            if any(arg.startswith("Name=block-device-mapping.snapshot-id") for arg in args):
                snapshot_id = args[-1].split("=")[-1]
                return {"Images": [item for item in self.owned_images.values()
                                   if ami.root_device(item)["SnapshotId"] == snapshot_id]
                                  + [{"ImageId": identifier} for identifier in self.extra_references]}
            if any(arg.startswith("Name=name,Values=") for arg in args):
                name = next(arg.split("=", 2)[2] for arg in args if arg.startswith("Name=name,Values="))
                return {"Images": [item for item in self.owned_images.values() if item["Name"] == name]}
            return {"Images": filtered(self.owned_images.values(), args)}
        if action == "describe-snapshots":
            if "--snapshot-ids" in args:
                snapshot = self.snapshots.get(args[args.index("--snapshot-ids") + 1])
                return {"Snapshots": [snapshot] if snapshot else []}
            return {"Snapshots": filtered(self.snapshots.values(), args)}
        if action == "describe-image-attribute":
            return {"LaunchPermissions": self.grants.get(args[1], [])}
        if action == "describe-snapshot-attribute":
            return {"CreateVolumePermissions": self.grants.get(args[1], [])}
        if action == "describe-instances":
            if "--instance-ids" in args:
                instance = self.builders.get(args[args.index("--instance-ids") + 1])
                instances = [instance] if instance else []
            else:
                instances = filtered((item for item in self.builders.values() if item["State"]["Name"] != "terminated"), args)
            return {"Reservations": [{"OwnerId": ACCOUNT, "Instances": instances}]}
        if action == "describe-volumes":
            return {"Volumes": [{"VolumeId": args[1], "Encrypted": True, "Size": ami.BUILDER_VOLUME_GIB, "VolumeType": "gp3"}]}
        if action == "stop-instances":
            self.builders[args[1]]["State"]["Name"] = "stopped"
            return {}
        if action == "create-image":
            instance_id = args[1]
            self.capture_calls.append(instance_id)
            [entry] = [item for item in self.images.state()["pending"].values() if item["instance_id"] == instance_id]
            self.assertEqual(entry["phase"], "creating")
            self.assertEqual(self.builders[instance_id]["State"]["Name"], "stopped")
            if code := self.capture_errors.get(instance_id):
                detail = f"An error occurred ({code}) when calling the CreateImage operation"
                raise ami.AwsError(action, ACCOUNT, REGION, detail)
            image_id, _ = self.install(entry, state=self.capture_states.get(instance_id, "available"))
            if instance_id in self.lost_replies:
                raise ami.AwsError(action, ACCOUNT, REGION, "connection dropped")
            return {"ImageId": image_id}
        if action == "deregister-image":
            image = self.owned_images.pop(args[1])
            result = {"Return": True}
            if "--delete-associated-snapshots" in args:
                snapshot_id = ami.root_device(image)["SnapshotId"]
                if not self.snapshot_failure:
                    del self.snapshots[snapshot_id]
                result["DeleteSnapshotResults"] = [{"SnapshotId": snapshot_id, "ReturnCode": (
                    "missing-permissions" if self.snapshot_failure else "success"
                )}]
            return result
        if action == "delete-snapshot":
            if self.snapshot_failure:
                detail = "An error occurred (UnauthorizedOperation) when calling the DeleteSnapshot operation"
                raise ami.AwsError(action, ACCOUNT, REGION, detail)
            del self.snapshots[args[1]]
            return {}
        self.fail(f"unexpected AWS call {service} {action} {args}")

    def install(self, entry, *, state="available"):
        with self.aws_lock:
            index = self.capture_index
            self.capture_index += 1
            image_id, snapshot_id = f"ami-{index:08x}", f"snap-{index:08x}"
            image = metadata(entry["architecture"], ami.BUILDER_VOLUME_GIB)
            ami.root_device(image)["SnapshotId"] = snapshot_id
            shared_tags = aws_tags(self.images.capture_tags(entry))
            arch = "x86" if entry["architecture"] == X86 else "arm"
            self.owned_images[image_id] = {**image, "Name": f"{ami.PROJECT}-ami-{arch}-{entry['build_id']}",
                                          "ImageId": image_id, "OwnerId": ACCOUNT, "Public": False, "State": state,
                                          "SourceImageId": entry["source"]["id"], "SourceImageRegion": REGION, "Tags": shared_tags}
            self.snapshots[snapshot_id] = {"SnapshotId": snapshot_id, "OwnerId": ACCOUNT, "Encrypted": True,
                                          "VolumeSize": ami.BUILDER_VOLUME_GIB, "State": "completed", "Progress": "100%", "Tags": shared_tags}
            return image_id, snapshot_id

    def attempts(self, plan, **build_ids):
        defaults = {X86: BUILD_ID, ARM: ARM_BUILD_ID}
        attempts = {}
        for arch in plan["build"]:
            build_id = build_ids.get(arch, defaults[arch])
            attempts[arch] = {"build_id": build_id, "workspace": ami.builder_name(arch, build_id)}
        return attempts

    def begin(self, arch=X86, build_id=BUILD_ID):
        plan = self.images.plan()
        attempts = self.attempts(plan, **{arch: build_id})
        selection = self.images.begin(plan, attempts)
        self.images.cancel_reservations({key: entry for key, entry in attempts.items() if key != arch})
        self.assert_pins(selection[arch], arch)
        self.add_builder(self.images.state()["pending"][arch], plan)
        return plan

    def add_builder(self, entry, plan):
        arch = entry["architecture"]
        suffix = entry["build_id"].zfill(17)
        instance_id = f"i-{suffix}"
        builder = metadata(arch, plan["root_volume_size_gib"])
        ami.root_device(builder).update({"VolumeId": f"vol-{suffix}", "DeleteOnTermination": True})
        with self.aws_lock:
            self.builders[instance_id] = {**builder, "ImageId": plan["sources"][arch], "InstanceId": instance_id,
                                          "State": {"Name": "running"}, "Tags": aws_tags(self.images.builder_tags(entry))}
        return instance_id

    def publish(self, arch=X86, build_id=BUILD_ID):
        plan = self.begin(arch, build_id)
        instance_id = f"i-{build_id.zfill(17)}"
        candidate = self.images.capture(arch, plan, build_id, instance_id)
        del self.builders[instance_id]
        self.images.publish(arch, plan, build_id)
        return candidate

    def assert_pins(self, image, arch):
        self.assertEqual(image["swift_version"], self.defaults["install_swift__version"])
        self.assertEqual(image["swiftly_version"], self.defaults["install_swift__swiftly_version"])
        self.assertEqual(image["swiftly_sha256"], self.defaults["install_swift__swiftly_sha256"][arch])

    def write_swift_defaults(self, **overrides):
        self.defaults_file.write_text(safe_dump({**self.defaults, **overrides}, sort_keys=False))

    def begin_pair(self):
        plan = self.images.plan()
        self.images.begin(plan, self.attempts(plan))
        pending = self.images.state()["pending"]
        instances = {arch: self.add_builder(entry, plan) for arch, entry in pending.items()}
        return plan, pending, instances

    def test_reservations_recheck_both_architectures_after_approval(self):
        plan = self.images.plan()
        attempts = self.attempts(plan)
        with self.assertRaisesRegex(ami.ImageError, "approved AMI plan"):
            self.images.begin(plan, {X86: attempts[X86]})
        duplicate = {**attempts, ARM: {"build_id": BUILD_ID, "workspace": ami.builder_name(ARM, BUILD_ID)}}
        with self.assertRaisesRegex(ami.ImageError, "approved AMI plan"):
            self.images.begin(plan, duplicate)
        self.defaults["install_swift__swiftly_sha256"][ARM] = "a" * 64
        self.write_swift_defaults()
        with self.assertRaisesRegex(ami.ImageError, "changed after preflight"):
            self.images.begin(plan, attempts)
        self.assertEqual(self.images.state()["pending"], {})

    def test_competing_reservations_cannot_overwrite_the_winning_pair(self):
        plan = self.images.plan()
        attempts = [self.attempts(plan), self.attempts(plan, x86_64="111111111111", arm64="222222222222")]
        barrier = threading.Barrier(2, timeout=5)
        inspect = self.images.plan

        def review():
            current = inspect()
            barrier.wait()
            return current

        def reserve(pair):
            try:
                return self.images.begin(plan, pair)
            except ami.ImageError as error:
                self.assertIn("changed after preflight", str(error))
                return None

        with patch.object(self.images, "plan", side_effect=review), ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(reserve, attempts))
        [winner] = [pair for pair, outcome in zip(attempts, outcomes) if outcome]
        [loser] = [pair for pair, outcome in zip(attempts, outcomes) if outcome is None]
        self.images.cancel_reservations(loser)
        pending = self.images.state()["pending"]
        self.assertEqual({arch: entry["build_id"] for arch, entry in pending.items()},
                         {arch: attempt["build_id"] for arch, attempt in winner.items()})
        self.images.update(winner[ARM]["build_id"], phase="creating")
        self.images.cancel_reservations(winner)
        self.assertEqual(list(self.images.state()["pending"]), [ARM])
        self.assertEqual(self.mutations, [])

    def check_overlapping_captures(self, first, second):
        plan, pending, instances = self.begin_pair()
        both_creating = threading.Barrier(2, timeout=5)
        release_second = threading.Event()
        self.before_create[instances[first]] = both_creating.wait

        def wait_for_publication():
            both_creating.wait()
            self.assertTrue(release_second.wait(5))

        self.before_create[instances[second]] = wait_for_publication

        def capture(arch):
            build_id = pending[arch]["build_id"]
            candidate = self.images.capture(arch, plan, build_id, instances[arch])
            with self.aws_lock:
                del self.builders[instances[arch]]
            self.images.publish(arch, plan, build_id)
            return candidate

        with ThreadPoolExecutor(max_workers=2) as workers:
            earlier = workers.submit(capture, first)
            later = workers.submit(capture, second)
            try:
                first_image = earlier.result(timeout=5)
                progress = self.images.plan(destroy=True)
                self.assertEqual(progress["active"], {first: first_image["image_id"]})
                self.assertEqual(list(progress["pending"]), [second])
                self.assertEqual(progress["pending"][second]["phase"], "creating")
                self.assertEqual(progress["pending"][second]["instance_id"], instances[second])
                self.assertEqual(progress["delete"], [])
                with self.assertRaisesRegex(ami.ImageError, "changed after preflight"):
                    self.images.retire(progress)
            finally:
                release_second.set()
            second_image = later.result(timeout=5)
        self.assertNotEqual(first_image["image_id"], second_image["image_id"])
        self.assertNotEqual(first_image["snapshot_id"], second_image["snapshot_id"])
        self.assertEqual(self.images.plan()["pending"], {})
        self.assertEqual(self.images.plan()["build"], [])
        self.assertCountEqual(self.capture_calls, instances.values())

    def test_x86_publishes_while_arm_is_still_capturing(self):
        self.check_overlapping_captures(X86, ARM)

    def test_arm_publishes_while_x86_is_still_capturing(self):
        self.check_overlapping_captures(ARM, X86)

    def test_rejected_capture_clears_only_its_builder_and_the_next_plan_retries_it(self):
        plan, pending, instances = self.begin_pair()
        self.capture_errors[instances[X86]] = "UnauthorizedOperation"
        with self.assertRaisesRegex(ami.AwsError, "UnauthorizedOperation"):
            self.images.capture(X86, plan, BUILD_ID, instances[X86])
        del self.builders[instances[X86]]
        self.assertTrue(self.images.clear_uncaptured(BUILD_ID, workspace=pending[X86]["workspace"]))
        self.assertEqual(self.images.state()["pending"], {ARM: pending[ARM]})
        arm = self.images.capture(ARM, plan, ARM_BUILD_ID, instances[ARM])
        del self.builders[instances[ARM]]
        self.images.publish(ARM, plan, ARM_BUILD_ID)
        retry = self.images.plan()
        self.assertEqual(retry["build"], [X86])
        self.assertEqual(retry["active"], {ARM: arm["image_id"]})

    def test_discard_removes_only_the_confirmed_attempt_while_its_sibling_is_live(self):
        plan, pending, instances = self.begin_pair()
        x86 = self.images.capture(X86, plan, BUILD_ID, instances[X86])
        del self.builders[instances[X86]]
        approved = self.images.plan(destroy=True)["pending"][X86]
        self.images.recover(BUILD_ID, discard=approved)
        self.assertEqual(self.images.state()["pending"], {ARM: pending[ARM]})
        self.assertIn(instances[ARM], self.builders)
        self.assertNotIn(x86["image_id"], self.owned_images)
        self.assertNotIn(x86["snapshot_id"], self.snapshots)

    def test_inventory_and_permissions_reject_an_instance_with_clashing_ownership(self):
        _, pending, instances = self.begin_pair()
        self.builders[instances[ARM]]["Architecture"] = X86
        with self.assertRaisesRegex(ami.ImageError, "without a matching local build record"):
            self.images.plan()
        with self.assertRaisesRegex(ami.ImageError, "does not match the local record"):
            self.images.check_builder_permissions(ARM, pending[ARM]["build_id"], instances[ARM])
        self.assertEqual(self.mutations, [])

    def test_legacy_pending_record_is_preserved_until_an_edit_upgrades_it(self):
        self.begin()
        del self.builders[INSTANCE_ID]
        value = self.images.state()
        entry = value["pending"][X86]
        entry["workspace"] = f"ami-x86-{BUILD_ID}"
        legacy = json.dumps({**value, "version": 1, "pending": entry})
        self.images.record.write_text(legacy)
        self.assertEqual(self.images.state()["pending"], {X86: entry})
        self.assertEqual(self.images.plan()["pending"], {X86: entry})
        self.assertEqual(self.images.record.read_text(), legacy)
        self.assertTrue(self.images.clear_uncaptured(BUILD_ID, workspace=entry["workspace"]))
        self.assertEqual(json.loads(self.images.record.read_text())["version"], 2)
        self.assertEqual(self.images.state()["pending"], {})

    def test_cancellation_during_snapshot_polling_preserves_the_capture_for_recovery(self):
        plan = self.begin()
        self.capture_states[INSTANCE_ID] = "pending"
        cancel = threading.Event()
        notices = []

        def progress(message):
            notices.append(message)
            cancel.set()

        with patch.object(ami, "CAPTURE_BACKOFF", (0, 60)), self.assertRaises(KeyboardInterrupt):
            self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID, cancel=cancel, progress=progress)
        self.assertEqual(notices, ["Creating snapshot · 100%"])
        pending = self.images.state()["pending"][X86]
        self.assertEqual(pending["phase"], "creating")
        self.owned_images[pending["image_id"]]["State"] = "available"
        del self.builders[INSTANCE_ID]
        self.images.recover(BUILD_ID)
        self.assertEqual(self.capture_calls, [INSTANCE_ID])
        self.assertEqual(self.images.plan()["active"], {X86: pending["image_id"]})

    def test_cancellation_after_stop_request_prevents_image_creation(self):
        plan = self.begin()
        cancel = threading.Event()

        def request(service, action, *args, **options):
            result = self.aws(service, action, *args, **options)
            if action == "stop-instances":
                cancel.set()
            return result

        with patch.object(self.images, "aws", side_effect=request), self.assertRaises(KeyboardInterrupt):
            self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID, cancel=cancel)
        self.assertEqual(self.mutations, ["stop-instances"])
        self.assertEqual(self.images.state()["pending"][X86]["phase"], "cleaned")

    def test_cancellation_after_creating_marker_clears_without_image_creation(self):
        plan = self.begin()
        cancel = threading.Event()
        update = self.images.update

        def cancel_after_write(*args, **kwargs):
            entry = update(*args, **kwargs)
            if kwargs.get("phase") == "creating":
                cancel.set()
            return entry

        with patch.object(self.images, "update", side_effect=cancel_after_write), self.assertRaises(KeyboardInterrupt):
            self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID, cancel=cancel)
        self.assertEqual(self.mutations, ["stop-instances"])
        self.assertEqual(self.images.state()["pending"][X86]["phase"], "cleaned")
        del self.builders[INSTANCE_ID]
        self.assertTrue(self.images.clear_uncaptured(BUILD_ID))

    def test_cancellation_preserves_a_definitive_create_rejection(self):
        plan = self.begin()
        cancel = threading.Event()
        self.capture_errors[INSTANCE_ID] = "UnauthorizedOperation"

        def cancel_on_rejection(service, action, *args, **options):
            try:
                return self.aws(service, action, *args, **options)
            except ami.AwsError:
                cancel.set()
                raise

        with patch.object(self.images, "aws", side_effect=cancel_on_rejection):
            with self.assertRaisesRegex(ami.AwsError, "UnauthorizedOperation"):
                self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID, cancel=cancel)
        self.assertEqual(self.capture_calls, [INSTANCE_ID])
        self.assertEqual(self.images.state()["pending"][X86]["phase"], "rejected")
        del self.builders[INSTANCE_ID]
        self.assertTrue(self.images.clear_uncaptured(BUILD_ID))

    def test_cancelled_capture_keeps_the_returned_id_without_a_second_request(self):
        plan = self.begin()
        cancel = threading.Event()

        def request(service, action, *args, **options):
            result = self.aws(service, action, *args, **options)
            if action == "create-image":
                cancel.set()
            return result

        with patch.object(self.images, "aws", side_effect=request), self.assertRaises(KeyboardInterrupt):
            self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID, cancel=cancel)
        pending = self.images.state()["pending"][X86]
        self.assertEqual(pending["phase"], "creating")
        self.assertEqual(list(self.owned_images), [pending["image_id"]])
        del self.builders[INSTANCE_ID]
        self.images.recover(BUILD_ID)
        self.assertEqual(self.capture_calls, [INSTANCE_ID])
        self.assertEqual(self.images.plan()["pending"], {})

    def test_cancellation_before_publication_keeps_the_verified_candidate(self):
        plan = self.begin()
        candidate = self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID)
        del self.builders[INSTANCE_ID]
        cancel = threading.Event()
        verify = self.images.recheck_inputs

        def recheck(*args):
            verify(*args)
            cancel.set()

        with patch.object(self.images, "recheck_inputs", side_effect=recheck), self.assertRaises(KeyboardInterrupt):
            self.images.publish(X86, plan, BUILD_ID, cancel=cancel)
        self.assertEqual(self.images.state()["pending"], {X86: candidate})
        self.assertEqual(self.images.state()["active"], {})

    def test_builder_requires_the_architecture_boot_mode_and_a_compatible_root_disk(self):
        for arch in (ARM, X86):
            del self.canonical[SOURCES[arch]]["BootMode"]
        self.assertEqual(self.images.canonical(ARM)["boot_mode"], "uefi")
        with self.assertRaisesRegex(ami.ImageError, "boot mode"):
            self.images.canonical(X86)
        ami.root_device(self.canonical[SOURCES[ARM]])["VolumeSize"] = 17
        with self.assertRaisesRegex(ami.ImageError, "root disk size"):
            self.images.canonical(ARM)

    def test_missing_project_images_require_bootstrap_before_launch(self):
        with self.assertRaisesRegex(ami.ImageError, "Run `make bootstrap`"):
            self.images.select(ARM)
        self.assertCountEqual(self.source_reads, [X86, ARM])
        self.assertEqual(self.mutations, [])
        self.assertFalse(self.images.record.exists())

    def test_selection_overlaps_reads_for_both_architectures(self):
        self.publish()
        arm = self.publish(ARM, ARM_BUILD_ID)
        before = self.images.record.read_bytes()
        self.mutations.clear()
        self.source_reads.clear()
        batches = {
            "inventory": threading.Barrier(3, timeout=5),
            "permissions": threading.Barrier(4, timeout=5),
            "parameters": threading.Barrier(2, timeout=5),
            "canonical": threading.Barrier(2, timeout=5),
        }
        requests = []

        def read(service, action, *args, mutation=False):
            if action.endswith("-attribute"):
                batch = "permissions"
            elif action == "get-parameter":
                batch = "parameters"
            elif action == "describe-images" and "--image-ids" in args:
                batch = "canonical"
            else:
                batch = "inventory"
            with self.aws_lock:
                requests.append(batch)
            batches[batch].wait()
            return self.aws(service, action, *args, mutation=mutation)

        with patch.object(self.images, "aws", side_effect=read):
            self.assertEqual(self.images.select(ARM)["id"], arm["image_id"])
        self.assertEqual(requests, ["inventory"] * 3 + ["permissions"] * 4 + ["parameters"] * 2 + ["canonical"] * 2)
        self.assertCountEqual(self.source_reads, [X86, ARM])
        self.assertEqual(self.images.record.read_bytes(), before)
        self.assertEqual(self.mutations, [])

    def test_selection_reports_permission_errors_in_record_order(self):
        x86 = self.publish()
        arm = self.publish(ARM, ARM_BUILD_ID)
        before = self.images.record.read_bytes()
        self.mutations.clear()
        self.source_reads.clear()
        x86_checked = threading.Event()
        failure = ami.AwsError("describe-snapshot-attribute", ACCOUNT, REGION, "connection dropped")

        def read(service, action, *args, mutation=False):
            if action == "describe-image-attribute" and args[1] == x86["image_id"]:
                x86_checked.set()
                return {"LaunchPermissions": [{"Group": "all"}]}
            if action == "describe-snapshot-attribute" and args[1] == arm["snapshot_id"]:
                self.assertTrue(x86_checked.wait(5))
                raise failure
            return self.aws(service, action, *args, mutation=mutation)

        with patch.object(self.images, "aws", side_effect=read), self.assertRaises(ami.AwsError) as raised:
            self.images.select(X86)
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.source_reads, [])
        self.assertEqual(self.images.record.read_bytes(), before)
        self.assertEqual(self.mutations, [])

    def test_both_architectures_must_be_current_before_using_either_image(self):
        self.publish()
        with self.assertRaisesRegex(ami.ImageError, "arm64 · No project AMI"):
            self.images.select(X86)
        arm = self.publish(ARM, "eeda00000000")
        image = self.images.select(ARM)
        self.assertEqual(image["id"], arm["image_id"])
        self.assertEqual(image["mode"], "ami")
        self.assertIsNone(image["build_id"])
        self.assertEqual(image["source_id"], SOURCES[ARM])
        self.assertEqual(image["root_volume_size_gib"], 16)
        self.assert_pins(image, ARM)
        self.assertEqual(self.images.plan()["build"], [])
        self.images.defect(arm["image_id"], "baseline compiler failed")
        with self.assertRaisesRegex(ami.ImageError, "Setup found a defect in AMI"):
            self.images.select(X86)
        self.assertEqual(self.images.plan()["build"], [ARM])

    def test_smaller_builders_replace_images_created_before_disk_sizes_were_recorded(self):
        with patch.object(ami, "BUILDER_VOLUME_GIB", 20):
            old = self.publish()
        with self.images.edit() as value:
            del value["active"][X86]["inputs"]["root_volume_size_gib"]
        plan = self.images.plan()
        self.assertEqual(plan["root_volume_size_gib"], 16)
        self.assertIn(X86, plan["build"])
        self.assertEqual(plan["delete"], [old["image_id"]])
        self.publish(X86, "eeda00000001")
        self.publish(ARM, "eeda00000002")
        self.images.retire(self.images.plan())
        self.assertNotIn(old["snapshot_id"], self.snapshots)
        self.assertEqual(self.images.select(X86)["root_volume_size_gib"], 16)

    def test_pending_image_with_the_old_disk_size_requires_recovery(self):
        with patch.object(ami, "BUILDER_VOLUME_GIB", 20):
            self.pending_candidate()
        with self.images.edit() as value:
            del value["pending"][X86]["inputs"]["root_volume_size_gib"]
        pending = self.images.plan()["pending"][X86]
        self.assertIn("image layout", pending["discard_reason"])
        self.assertEqual(self.mutations, [])
        self.images.recover(BUILD_ID, discard=pending)
        self.assertEqual(self.images.state()["pending"], {})

    def test_storage_estimates_use_only_measured_snapshots_that_will_be_kept(self):
        x86 = self.publish()
        arm = self.publish(ARM, "eeda00000000")
        self.snapshots[x86["snapshot_id"]]["FullSnapshotSizeInBytes"] = 7 * 1024**3
        self.assertEqual(self.images.plan()["retained_snapshot_bytes"], {X86: 7 * 1024**3})
        self.snapshots[arm["snapshot_id"]]["FullSnapshotSizeInBytes"] = 6 * 1024**3
        self.images.defect(x86["image_id"], "missing compiler")
        self.assertEqual(self.images.plan()["retained_snapshot_bytes"], {ARM: 6 * 1024**3})
        self.assertEqual(self.images.plan(destroy=True)["retained_snapshot_bytes"], {})

    def test_fingerprints_include_baked_inputs_and_ignore_session_extras(self):
        before = {arch: ami.fingerprints(self.infra, arch) for arch in SOURCES}
        extras = self.infra / "ansible/roles/install_swift/tasks/extras.yml"
        extras.write_text("[]\n")
        self.assertEqual(before, {arch: ami.fingerprints(self.infra, arch) for arch in SOURCES})
        prepare = self.infra / "ansible/roles/prepare_machine/defaults/main.yml"
        prepare.write_text(prepare.read_text().replace("transparent_hugepage=never", "transparent_hugepage=madvise"))
        self.assertNotEqual(before[X86], ami.fingerprints(self.infra, X86))

    def test_swift_prefetch_helper_changes_both_images_but_session_cleanup_does_not(self):
        before = {arch: ami.fingerprints(self.infra, arch) for arch in SOURCES}
        role = self.infra / "ansible/roles/install_swift"
        (role / "tasks/stop-warmup.yml").write_text("[]\n")
        self.assertEqual(before, {arch: ami.fingerprints(self.infra, arch) for arch in SOURCES})
        (role / "files/prefetch-swift.sh").write_text("exit 0\n")
        for arch in SOURCES:
            self.assertNotEqual(before[arch]["hash"], ami.fingerprints(self.infra, arch)["hash"])

    def test_ubuntu_release_override_changes_canonical_parameters_and_both_fingerprints(self):
        defaults = json.loads((self.infra / "config.json").read_bytes())
        release = "24.04" if defaults["ubuntu_release"] != "24.04" else "26.04"
        self.publish()
        self.publish(ARM, "eeda00000000")
        before = self.images.plan()
        self.assertEqual(before["build"], [])

        self.images.aws.reset_mock()
        (self.infra / "config.local.json").write_text(json.dumps({
            "ubuntu_release": release,
        }))
        after = self.images.plan()
        self.assertEqual(after["build"], [X86, ARM])
        self.assertEqual(after["sources"], before["sources"])
        for arch in (X86, ARM):
            self.assertNotEqual(after["inputs"][arch]["hash"], before["inputs"][arch]["hash"])
        reads = {call.args[3] for call in self.images.aws.call_args_list if call.args[:2] == ("ssm", "get-parameter")}
        self.assertEqual(reads, {
            f"/aws/service/canonical/ubuntu/server/{release}/stable/current/{machine}/hvm/ebs-gp3/ami-id"
            for machine in ("amd64", "arm64")
        })

    def test_arm_checksum_change_only_replaces_arm_image(self):
        self.publish()
        self.publish(ARM, "eeda00000000")
        self.assertEqual(self.images.plan()["build"], [])
        self.images.select(X86)
        self.defaults["install_swift__swiftly_sha256"][ARM] = "a" * 64
        self.write_swift_defaults()
        plan = self.images.plan()
        self.assertEqual(plan["build"], [ARM])
        self.assertEqual(plan["inputs"][ARM]["swiftly_sha256"], "a" * 64)
        with self.assertRaisesRegex(ami.ImageError, "arm64.*Swift pins"):
            self.images.select(X86)

    def test_swift_and_swiftly_pins_stale_both_architectures(self):
        before = {arch: ami.fingerprints(self.infra, arch)["hash"] for arch in SOURCES}
        for pin in ("install_swift__version", "install_swift__swiftly_version"):
            with self.subTest(pin=pin):
                self.write_swift_defaults(**{pin: "8.7.6"})
                for arch in SOURCES:
                    self.assertNotEqual(before[arch], ami.fingerprints(self.infra, arch)["hash"])

    def test_invalid_role_pins_fail_before_selecting_an_image(self):
        checksums = self.defaults["install_swift__swiftly_sha256"]
        for key, value in (("install_swift__version", "main-snapshot"),
                           ("install_swift__swiftly_version", None),
                           ("install_swift__swiftly_sha256", {X86: checksums[X86]}),
                           ("install_swift__swiftly_sha256", {**checksums, ARM: "A" * 64})):
            with self.subTest(key=key, value=value):
                self.write_swift_defaults(**{key: value})
                with self.assertRaisesRegex(ami.ImageError, key):
                    self.images.select(ARM)
        self.assertEqual(self.source_reads, [])

    def test_builder_permissions_dry_run_uses_the_capture_arguments(self):
        plan = self.begin()
        argv = ["ami.py", ACCOUNT, REGION, "test", "check-builder-permissions", X86, BUILD_ID, INSTANCE_ID]
        login = subprocess.CompletedProcess([], 0, json.dumps({"Account": ACCOUNT}), "")
        owned = subprocess.CompletedProcess([], 0, json.dumps(self.aws("ec2", "describe-instances", "--instance-ids", INSTANCE_ID)), "")
        responses = [login, owned, aws_operation_error("StopInstances", "DryRunOperation"),
                     aws_operation_error("CreateImage", "DryRunOperation")]
        before = self.images.record.read_bytes()
        with (patch.object(ami, "INFRA", self.infra), patch.object(ami.sys, "argv", argv),
              patch.object(ami.subprocess, "run", side_effect=responses) as run):
            self.assertEqual(ami.main(), 0)
        probes = [call.args[0] for call in run.call_args_list[2:]]
        self.assertEqual(self.images.record.read_bytes(), before)
        self.assertEqual(self.builders[INSTANCE_ID]["State"]["Name"], "running")
        capture_tags = json.loads(probes[1][-2])
        entry = self.images.state()["pending"][X86]
        tags = aws_tags(self.images.capture_tags(entry))
        tags.append({"Key": "source", "Value": "https://github.com/MahdiBM/blog-material"})
        self.assertEqual(capture_tags, [{"ResourceType": kind, "Tags": tags} for kind in ("image", "snapshot")])
        self.assertNotIn("source", self.images.capture_tags(entry))
        self.assertEqual(probes[1][probes[1].index("--name") + 1], f"{ami.PROJECT}-ami-x86-{BUILD_ID}")

        self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID)
        actual = [call.args for call in self.images.aws.call_args_list if call.kwargs.get("mutation")]
        scope = ["--profile", "test", "--region", REGION, "--output", "json"]
        self.assertEqual(probes, [["aws", *args[:2], *scope, *args[2:], "--dry-run"] for args in actual])

    def test_builder_permissions_requires_dry_run_operation_codes(self):
        self.begin()
        images = ami.Images(ACCOUNT, REGION, "test", infra=self.infra)
        login = subprocess.CompletedProcess([], 0, json.dumps({"Account": ACCOUNT}), "")
        owned = subprocess.CompletedProcess([], 0, json.dumps(self.aws("ec2", "describe-instances", "--instance-ids", INSTANCE_ID)), "")
        allowed = aws_operation_error("StopInstances", "DryRunOperation")
        denied_stop = aws_operation_error("StopInstances", "UnauthorizedOperation")
        denied_capture = aws_operation_error("CreateImage", "UnauthorizedOperation")
        misleading = subprocess.CompletedProcess([], 255, "", "The config profile (DryRunOperation) could not be found")
        unexpected = subprocess.CompletedProcess([], 0, "{}", "")
        for responses, message in (
            ([denied_stop], "ec2:StopInstances"),
            ([allowed, denied_capture], "ec2:CreateImage and ec2:CreateTags on the AMI and snapshots"),
            ([misleading], "The config profile"),
            ([unexpected], "unexpected success"),
        ):
            with self.subTest(message=message), patch.object(ami.subprocess, "run", side_effect=[login, owned, *responses]) as run:
                with self.assertRaisesRegex(ami.ImageError, message):
                    images.check_builder_permissions(X86, BUILD_ID, INSTANCE_ID)
                self.assertEqual(run.call_count, 2 + len(responses))

    def test_builder_workspace_matches_attempt_and_architecture(self):
        plan = self.images.plan()
        for workspace in (
            f"ami-x86-{BUILD_ID}", f"ami-builder-arm-{BUILD_ID}", "ami-builder-x86-012345abcdef",
        ):
            with self.subTest(workspace=workspace), self.assertRaisesRegex(ami.ImageError, "Invalid workspace"):
                attempts = self.attempts(plan)
                attempts[X86]["workspace"] = workspace
                self.images.begin(plan, attempts)
        self.assertFalse(self.images.record.exists())

        self.begin()
        saved = self.images.state()
        for workspace in (
            f"ami-arm-{BUILD_ID}", f"ami-builder-arm-{BUILD_ID}", "ami-builder-x86-012345abcdef",
        ):
            with self.subTest(workspace=workspace):
                invalid = copy.deepcopy(saved)
                invalid["pending"][X86]["workspace"] = workspace
                self.images.record.write_text(json.dumps(invalid))
                with self.assertRaisesRegex(ami.ImageError, "Cannot read the AMI record"):
                    self.images.state()

    def test_lost_capture_reply_can_be_recovered_without_second_capture(self):
        plan = self.begin()
        self.lost_replies.add(INSTANCE_ID)
        self.capture_states[INSTANCE_ID] = "pending"
        with (
            patch.object(ami, "CAPTURE_BACKOFF", (0, 60)), patch.object(ami.time, "sleep"), patch("builtins.print") as progress,
            self.assertRaisesRegex(ami.ImageError, "Timed out waiting for AWS to confirm image creation"),
        ):
            self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID)
        pending = self.images.plan()["pending"][X86]
        progress.assert_called_once_with(
            f"  Waiting for AWS to confirm image creation · {pending['image_id']} · {pending['snapshot_id']} (100%) · Will check again in 60s",
            flush=True,
        )
        self.owned_images[pending["image_id"]]["State"] = "available"
        del self.builders[INSTANCE_ID]
        self.images.recover(BUILD_ID)
        self.assertEqual(self.mutations, ["stop-instances", "create-image"])
        self.assertEqual(self.images.plan()["active"][X86], pending["image_id"])

    def test_legacy_named_image_can_still_be_selected_and_retired(self):
        self.publish()
        self.publish(ARM, "eeda00000000")
        legacy = self.images.state()
        entry = legacy["active"][X86]
        entry["workspace"] = f"ami-x86-{BUILD_ID}"
        self.images.record.write_text(json.dumps({**legacy, "version": 1, "pending": None}))
        image_id = entry["image_id"]
        snapshot_id = entry["snapshot_id"]
        self.assertEqual(self.images.select(X86)["id"], image_id)
        self.images.retire(self.images.plan(destroy=True))
        self.assertNotIn(image_id, self.owned_images)
        self.assertNotIn(snapshot_id, self.snapshots)

    def test_image_cleanup_does_not_require_valid_config(self):
        entry = self.publish()
        (self.infra / "config.local.json").write_text("{")
        self.images.retire(self.images.plan(destroy=True))
        self.assertNotIn(entry["image_id"], self.owned_images)
        self.assertNotIn(entry["snapshot_id"], self.snapshots)

    def test_capture_rechecks_inputs_before_publication(self):
        plan = self.begin()
        self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID)
        del self.builders[INSTANCE_ID]
        new_id = "ami-0000000e"
        self.canonical[new_id] = {**self.canonical[SOURCES[X86]], "ImageId": new_id}
        self.sources[X86] = new_id
        with self.assertRaisesRegex(ami.ImageError, "changed after preflight"):
            self.images.publish(X86, plan, BUILD_ID)
        pending = self.images.plan()["pending"][X86]
        self.assertEqual(pending["phase"], "candidate")
        self.assertIn(new_id, pending["discard_reason"])
        self.images.recover(BUILD_ID, discard=pending)
        self.assertEqual(self.images.plan()["build"], [X86, ARM])

    def pending_candidate(self):
        plan = self.begin()
        entry = self.images.capture(X86, plan, BUILD_ID, INSTANCE_ID)
        del self.builders[INSTANCE_ID]
        self.mutations.clear()
        return entry

    def test_discard_rechecks_stale_inputs_and_preserves_the_published_pair(self):
        self.publish(X86, "eeda00000001")
        self.publish(ARM, "eeda00000002")
        active = self.images.state()["active"]
        self.images.defect(active[X86]["image_id"], "missing compiler")
        entry = self.pending_candidate()
        self.assertNotIn("discard_reason", self.images.plan()["pending"][X86])
        self.write_swift_defaults(install_swift__version="9.8.7")
        approved = self.images.plan()["pending"][X86]
        self.assertIn("setup inputs changed", approved["discard_reason"])
        self.assertIn("Swift pins", approved["discard_reason"])
        self.write_swift_defaults()
        with self.assertRaisesRegex(ami.ImageError, "reason to discard"):
            self.images.recover(BUILD_ID, discard=approved)
        self.assertEqual(self.images.state()["pending"][X86], entry)
        self.assertEqual(self.mutations, [])

        self.write_swift_defaults(install_swift__version="9.8.7")
        self.snapshot_failure = True
        with self.assertRaisesRegex(ami.ImageError, "missing-permissions"):
            self.images.recover(BUILD_ID, discard=approved)
        retry = self.images.plan()["pending"][X86]
        self.assertEqual(retry["phase"], "discarding")
        self.assertEqual(retry["snapshot_id"], entry["snapshot_id"])
        self.snapshot_failure = False
        self.images.recover(BUILD_ID, discard=retry)
        self.assertEqual(self.mutations, ["deregister-image", "delete-snapshot"])
        self.assertEqual(self.images.state()["pending"], {})
        self.assertEqual(self.images.state()["active"], active)
        self.assertCountEqual(self.owned_images, [item["image_id"] for item in active.values()])
        self.assertCountEqual(self.snapshots, [item["snapshot_id"] for item in active.values()])

    def test_only_confirmed_failures_offer_discard_of_an_unchanged_build(self):
        entry = self.pending_candidate()
        image = self.owned_images[entry["image_id"]]
        snapshot = self.snapshots[entry["snapshot_id"]]
        for image_state, snapshot_state, failed in (
            ("available", "completed", False), ("pending", "pending", False), ("transient", "completed", False),
            ("available", "pending", False), ("disabled", "completed", False), ("failed", "completed", True),
            ("error", "completed", True), ("available", "error", True),
        ):
            with self.subTest(image=image_state, snapshot=snapshot_state):
                image["State"], snapshot["State"] = image_state, snapshot_state
                self.assertEqual("discard_reason" in self.images.plan()["pending"][X86], failed)
        self.assertEqual(self.mutations, [])

    def test_failed_capture_without_a_root_snapshot_can_be_discarded(self):
        entry = self.pending_candidate()
        image = self.owned_images[entry["image_id"]]
        image.update(State="failed", BlockDeviceMappings=[])
        self.snapshots.clear()
        self.images.update(BUILD_ID, phase="creating", snapshot_id=None)
        approved = self.images.plan()["pending"][X86]
        self.assertIn("failed", approved["discard_reason"])
        self.images.recover(BUILD_ID, discard=approved)
        self.assertEqual(self.mutations, ["deregister-image"])
        self.assertEqual(self.images.state()["pending"], {})

    def test_changes_to_pending_resources_block_discard(self):
        entry = self.pending_candidate()
        self.write_swift_defaults(install_swift__version="9.8.7")
        pending = self.images.plan()["pending"][X86]
        for key in ("image_id", "snapshot_id"):
            with self.subTest(key=key), self.assertRaisesRegex(ami.ImageError, "changed after confirmation"):
                self.images.recover(BUILD_ID, discard={**pending, key: None})
        self.grants[entry["snapshot_id"]] = [{"Group": "all"}]
        with self.assertRaisesRegex(ami.ImageError, "external or unverified"):
            self.images.recover(BUILD_ID, discard=pending)
        self.grants.clear()
        self.extra_references.add("ami-0000000a")
        with self.assertRaisesRegex(ami.ImageError, "still referenced"):
            self.images.recover(BUILD_ID, discard=pending)
        self.assertEqual(self.images.state()["pending"][X86], entry)
        self.extra_references.clear()
        self.snapshots.clear()
        self.assertNotIn("discard_reason", self.images.plan()["pending"][X86])
        with self.assertRaisesRegex(ami.ImageError, "did not return"):
            self.images.recover(BUILD_ID, discard=pending)
        self.assertEqual(self.mutations, [])
        self.assertEqual(self.images.state()["pending"][X86], entry)

    def test_interrupted_discard_cannot_adopt_resources_missing_from_the_confirmation(self):
        entry = self.pending_candidate()
        for key in ("image_id", "snapshot_id"):
            with self.subTest(key=key):
                self.images.update(BUILD_ID, phase="discarding", **{key: None})
                with self.assertRaisesRegex(ami.ImageError, "Conflicting"):
                    self.images.plan()
                self.images.update(BUILD_ID, **{key: entry[key]})
        self.assertEqual(self.mutations, [])

    def test_pending_recovery_cannot_remove_a_published_image_or_snapshot(self):
        published = self.publish(ARM, "eeda00000001")
        pending = self.pending_candidate()
        for key in ("image_id", "snapshot_id"):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ami.ImageError, "belongs to multiple AMI records"):
                    self.images.update(BUILD_ID, **{key: published[key]})
                with self.assertRaisesRegex(ami.ImageError, "changed after confirmation"):
                    self.images.recover(BUILD_ID, discard={**pending, key: published[key]})
                self.assertEqual(self.images.state()["pending"][X86], pending)
        self.assertEqual(self.mutations, [])

    def test_explicit_discard_recovers_interrupt_before_create_image(self):
        self.begin()
        self.images.update(BUILD_ID, phase="creating", instance_id=INSTANCE_ID)
        del self.builders[INSTANCE_ID]
        with self.assertRaisesRegex(ami.ImageError, "Timed out waiting for AWS to confirm image creation"):
            self.images.recover(BUILD_ID)
        self.images.recover(BUILD_ID, discard=self.images.plan(destroy=True)["pending"][X86])
        self.assertEqual(self.images.plan()["pending"], {})
        self.assertEqual(self.mutations, [])

    def test_interrupted_setup_cannot_clear_the_attempt_while_the_builder_is_live(self):
        self.begin()
        self.assertEqual(self.images.plan(destroy=True)["pending"][X86]["instance_id"], INSTANCE_ID)
        with self.assertRaisesRegex(ami.ImageError, INSTANCE_ID):
            self.images.recover(BUILD_ID, discard=self.images.plan(destroy=True)["pending"][X86])
        self.assertEqual(self.images.state()["pending"][X86]["build_id"], BUILD_ID)
        self.assertEqual(self.mutations, [])

    def test_cleanup_checks_the_workspace_when_live_builder_tags_conflict(self):
        _, pending, instances = self.begin_pair()
        builder = self.builders[instances[X86]]
        for key, value in (("build-id", "fedcba987654"), ("purpose", "session"), ("session-costs", "unrelated")):
            with self.subTest(tag=key):
                builder["Tags"] = aws_tags({**self.images.builder_tags(pending[X86]), f"{ami.PROJECT}-{key}": value})
                with self.assertRaisesRegex(ami.ImageError, "active without a matching local build record"):
                    self.images.clear_uncaptured(BUILD_ID)
        self.assertEqual(self.images.state()["pending"], pending)
        del self.builders[instances[X86]]
        self.assertTrue(self.images.clear_uncaptured(BUILD_ID))
        self.assertEqual(self.images.state()["pending"], {ARM: pending[ARM]})

    def test_failed_build_clears_only_its_pending_record_after_teardown(self):
        self.publish(ARM, "012345abcdef")
        before = self.images.state()
        for phase in ("planned", "cleaned", "rejected"):
            with self.subTest(phase=phase):
                self.begin()
                if phase != "planned":
                    self.images.update(BUILD_ID, phase=phase, instance_id=INSTANCE_ID)
                del self.builders[INSTANCE_ID]
                self.assertTrue(self.images.clear_uncaptured(BUILD_ID))
                self.assertEqual(self.images.state(), before)
        self.assertEqual(self.mutations, ["stop-instances", "create-image"])

    def test_uncertain_capture_cannot_be_cleared_automatically(self):
        self.begin()
        del self.builders[INSTANCE_ID]
        for phase in ("creating", "candidate", "discarding"):
            with self.subTest(phase=phase):
                pending = self.images.update(BUILD_ID, phase=phase, instance_id=INSTANCE_ID)
                self.assertFalse(self.images.clear_uncaptured(BUILD_ID))
                self.assertEqual(self.images.state()["pending"][X86], pending)
        self.assertEqual(self.mutations, [])

    def test_unexpected_capture_resources_preserve_the_failed_build_record(self):
        self.begin()
        del self.builders[INSTANCE_ID]
        pending = self.images.state()["pending"][X86]
        image_id, snapshot_id = self.install(pending)
        for resources, identifier in ((self.owned_images, image_id), (self.snapshots, snapshot_id)):
            with self.subTest(remaining=identifier):
                with self.assertRaisesRegex(ami.ImageError, BUILD_ID):
                    self.images.clear_uncaptured(BUILD_ID)
                self.assertEqual(self.images.state()["pending"][X86], pending)
                del resources[identifier]
        self.assertEqual(self.mutations, [])

    def test_reports_ownership_and_snapshot_permission_conflicts(self):
        entry = self.publish()
        bad_image = self.owned_images[entry["image_id"]]
        actual = copy.deepcopy(bad_image)
        bad_image["SourceImageRegion"] = "us-east-1"
        with self.assertRaisesRegex(ami.ImageError, "image metadata"):
            self.images.plan()
        self.owned_images[entry["image_id"]] = actual
        self.grants[entry["snapshot_id"]] = [{"Group": "all"}]
        with self.assertRaisesRegex(ami.ImageError, "external or unverified permissions"):
            self.images.plan(destroy=True)

    def test_shared_snapshot_stops_retirement_before_cloud_mutation(self):
        entry = self.publish()
        self.extra_references = {"ami-0000000a"}
        plan = self.images.plan(destroy=True)
        with self.assertRaisesRegex(ami.ImageError, "still referenced"):
            self.images.retire(plan)
        self.assertIn(entry["image_id"], self.owned_images)
        self.assertIn(entry["snapshot_id"], self.snapshots)
        self.assertNotIn("deregister-image", self.mutations)

    def test_interrupted_retirement_preserves_snapshot_id_and_can_continue(self):
        entry = self.publish()
        self.snapshot_failure = True
        with self.assertRaisesRegex(ami.ImageError, "missing-permissions"):
            self.images.retire(self.images.plan(destroy=True))
        self.assertNotIn(entry["image_id"], self.owned_images)
        self.assertIn(entry["snapshot_id"], self.snapshots)
        self.assertEqual(self.images.state()["retiring"][entry["image_id"]]["snapshot_id"], entry["snapshot_id"])
        self.snapshot_failure = False
        self.images.retire(self.images.plan(destroy=True))
        self.assertNotIn(entry["snapshot_id"], self.snapshots)
        self.assertEqual(self.images.plan(destroy=True)["snapshots"], [])
        self.assertEqual(self.mutations.count("deregister-image"), 1)

    def test_unrecorded_resources_are_reported_without_mutation(self):
        entry = self.publish()
        self.images.record.unlink()
        with self.assertRaisesRegex(ami.ImageError, f"Unrecorded AMI resources.*{entry['image_id']}"):
            self.images.plan(destroy=True)
        self.assertEqual(self.mutations, ["stop-instances", "create-image"])

    def test_symbolic_link_record_is_rejected(self):
        self.images.directory.parent.mkdir(mode=0o700)
        self.images.directory.mkdir(mode=0o700)
        self.images.record.symlink_to(self.infra / "missing")
        with self.assertRaisesRegex(ami.ImageError, "Symbolic links"):
            self.images.plan()

    def test_replacement_recovers_interrupted_arm_capture_and_retries_snapshot_cleanup(self):
        old_x86 = self.publish()
        old_arm = self.publish(ARM, "eeda00000000")
        self.mutations.clear()

        new_source = "ami-0000000e"
        self.canonical[new_source] = {**self.canonical[SOURCES[X86]], "ImageId": new_source}
        self.sources[X86] = new_source
        plan = self.images.plan()
        self.assertEqual(plan["build"], [X86])
        with self.assertRaisesRegex(ami.ImageError, "build the replacement AMIs"):
            self.images.retire(plan)
        self.assertEqual(self.mutations, [])
        new_x86 = self.publish(X86, "eeda00000001")
        self.assertEqual(self.images.plan()["active"][ARM], old_arm["image_id"])

        self.defaults["install_swift__swiftly_sha256"][ARM] = "a" * 64
        self.write_swift_defaults()
        arm_attempt = "eeda00000002"
        arm_instance = f"i-{arm_attempt.zfill(17)}"
        plan = self.begin(ARM, arm_attempt)
        self.assertEqual(plan["build"], [ARM])
        self.capture_states[arm_instance] = "pending"
        with self.assertRaisesRegex(ami.ImageError, "Timed out waiting"):
            self.images.capture(ARM, plan, arm_attempt, arm_instance)
        del self.builders[arm_instance]
        interrupted = self.images.plan()
        self.assertEqual(interrupted["active"], {X86: new_x86["image_id"], ARM: old_arm["image_id"]})
        with self.assertRaisesRegex(ami.ImageError, "changed after preflight"):
            self.images.retire(interrupted)
        new_arm = interrupted["pending"][ARM]
        self.assertEqual(new_arm["phase"], "creating")
        self.owned_images[new_arm["image_id"]]["State"] = "available"
        self.images.recover(arm_attempt)

        plan = self.images.plan()
        expected = {X86: new_x86["image_id"], ARM: new_arm["image_id"]}
        self.assertEqual(plan["active"], expected)
        self.assertEqual(plan["build"], [])
        self.assertCountEqual(plan["delete"], [old_x86["image_id"], old_arm["image_id"]])
        self.assertCountEqual(self.owned_images, [*expected.values(), *plan["delete"]])
        self.snapshot_failure = True
        with self.assertRaisesRegex(ami.ImageError, "missing-permissions"):
            self.images.retire(plan)
        self.assertNotIn(old_x86["image_id"], self.owned_images)
        retry = self.images.plan()
        self.assertIn(old_x86["snapshot_id"], retry["snapshots"])
        self.assertEqual(retry["active"], expected)
        self.assertEqual(retry["build"], [])
        self.snapshot_failure = False
        self.snapshots[new_x86["snapshot_id"]]["FullSnapshotSizeInBytes"] = 7 * 1024**3
        self.snapshots[new_arm["snapshot_id"]]["FullSnapshotSizeInBytes"] = 6 * 1024**3
        final = self.images.retire(retry)

        self.assertEqual(final["active"], expected)
        self.assertEqual(final["delete"], [])
        self.assertCountEqual(final["snapshots"], self.snapshots)
        self.assertEqual(final["retained_snapshot_bytes"], {X86: 7 * 1024**3, ARM: 6 * 1024**3})
        for arch, entry in ((X86, new_x86), (ARM, new_arm)):
            self.assertEqual(self.images.select(arch)["id"], entry["image_id"])
        self.assertCountEqual(self.owned_images, expected.values())
        self.assertCountEqual(self.snapshots, [new_x86["snapshot_id"], new_arm["snapshot_id"]])
        self.assertEqual(self.mutations, ["stop-instances", "create-image"] * 2
                         + ["deregister-image", "delete-snapshot", "deregister-image"])


class AwsCliTests(unittest.TestCase):
    def test_scopes_account_commands_and_allows_aws_cli_to_collect_all_pages(self):
        images = ami.Images(ACCOUNT, REGION, "profile")
        with patch.object(ami.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"Images":[]}', "")) as run:
            self.assertEqual(images.aws("ec2", "describe-images"), {"Images": []})
        args = run.call_args.args[0]
        self.assertEqual(args, ["aws", "ec2", "describe-images", "--profile", "profile", "--region", REGION, "--output", "json"])
        self.assertEqual(run.call_args.kwargs["env"]["AWS_PAGER"], "")
        self.assertEqual(run.call_args.kwargs["env"]["AWS_CLI_ERROR_FORMAT"], "legacy")

    def test_incomplete_inventory_fails_closed(self):
        images = ami.Images(ACCOUNT, REGION, "profile")
        with patch.object(ami.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps({"NextToken": "remaining"}), "")):
            with self.assertRaisesRegex(ami.ImageError, "incomplete JSON response"):
                images.aws("ec2", "describe-images")
