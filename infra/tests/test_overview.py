import json
import os
import pty
import subprocess
import tempfile
import unittest
from pathlib import Path

from infra.ansible.playbooks.filter_plugins import machines
from infra.ansible.playbooks.filter_plugins.session_ownership import bench_session_inventory
from infra.tests.test_offers import price_list


INFRA = Path(__file__).resolve().parents[1]
ANSIBLE = INFRA / "ansible"
PROJECT = "mahdibm-materials"
INVENTORY_REQUESTS = ["sts get-caller-identity", "configure get", "ec2 describe-instances", "ec2 describe-volumes"]
AWS = """#!/usr/bin/env python3
import json
import os
import sys

arguments = sys.argv[1:]
with open(os.environ["TEST_AWS_REQUESTS"], "a") as requests:
    requests.write(json.dumps(arguments) + "\\n")
if "--profile" not in arguments or arguments[arguments.index("--profile") + 1] != "test-profile":
    sys.exit("Expected fake AWS profile")
operation = " ".join(arguments[:2])
responses = json.loads(os.environ["TEST_AWS_RESPONSES"])
if operation == "pricing get-products":
    service = arguments[arguments.index("--service-code") + 1]
    if operation + " " + service in responses:
        operation += " " + service
if operation not in responses:
    sys.exit("Unexpected fake AWS request: " + operation)
response = responses[operation]
if isinstance(response, dict) and "error" in response:
    sys.exit(response["error"])
print(response if isinstance(response, str) else json.dumps(response))
"""
MAKE = """#!/usr/bin/env bash
[ "$3" = list-machine-prices ] || exit 2
printf '%s\\n' "$MACHINES_MIN_GEN" "$MACHINES_MAX_GEN" "$MACHINES_MIN_CPU" "$MACHINES_MAX_CPU" \\
    "$MACHINES_FAMILY" "$MACHINES_ARCH" "$MACHINES_BARE_METAL" "$MACHINES_PMU"
"""


class MachineListAliasTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        make = self.root / "make"
        make.write_text(MAKE)
        make.chmod(0o700)
        pager = self.root / "test-pager"
        pager.write_text("#!/usr/bin/env bash\nprintf 'pager used\\n'\ncat\n")
        pager.chmod(0o700)
        self.env = {
            **os.environ,
            "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
            "PAGER": str(pager),
            "TERM": "dumb",
        }

    def run_list(self, arguments, *, terminal=False):
        master, slave = pty.openpty() if terminal else (None, subprocess.PIPE)
        try:
            result = subprocess.run(
                [str(INFRA / "scripts" / "list-machines.sh"), *arguments],
                cwd=self.root, env=self.env, text=True, stdout=slave, stderr=subprocess.PIPE, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            if terminal:
                return os.read(master, 4096).decode()
            return result.stdout
        finally:
            if terminal:
                os.close(master)
                os.close(slave)

    def test_short_and_long_machine_filters_match(self):
        aliases = "-g 7 -G 9 -c 2 -C 64 -f c,m -a arm64 -b -p".split()
        long_flags = "--min-gen=7 --max-gen=9 --min-cpu=2 --max-cpu=64 --family=c,m --arch=arm64 --bare-metal --pmu".split()
        for arguments in (aliases, long_flags):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_list(arguments).splitlines(), ["7", "9", "2", "64", "c,m", "arm64", "true", "true"])

    def test_short_pager_and_help_flags_match(self):
        self.assertIn("pager used", self.run_list([], terminal=True))
        for flag in ("-P", "--no-pager"):
            with self.subTest(flag=flag):
                self.assertNotIn("pager used", self.run_list([flag], terminal=True))
        self.assertEqual(self.run_list(["-h"]), self.run_list(["--help"]))


def project_tags(name, build_id=None):
    tags = {"Project": PROJECT, f"{PROJECT}-session-costs": name}
    if build_id:
        tags.update({f"{PROJECT}-purpose": "builder", f"{PROJECT}-build-id": build_id})
    return [{"Key": key, "Value": value} for key, value in tags.items()]


class SessionInventoryTests(unittest.TestCase):
    def setUp(self):
        self.sessions = {"bench": {"instance_id": "i-known", "root_volume_id": "vol-known"}}
        self.machine = {
            "id": "i-known", "state": "running", "type": "c7g.large", "zone": "us-east-2a", "tags": project_tags("bench"),
            "root": "/dev/sda1", "devices": [{"name": "/dev/sda1", "id": "vol-known"}],
        }
        self.disk = {
            "id": "vol-known", "state": "in-use", "size": 20, "zone": "us-east-2a", "tags": project_tags("bench"),
            "instances": ["i-known"],
        }

    def inventory(self, machines, disks):
        return bench_session_inventory(self.sessions, machines, disks, PROJECT, "123456789012", "us-east-2", "Project")

    def test_only_the_verified_root_disk_is_covered_by_the_session(self):
        self.assertEqual(self.inventory([self.machine], [self.disk])["warnings"], [])
        extra = {**self.disk, "id": "vol-extra"}
        self.machine["devices"].append({"name": "/dev/sdb", "id": extra["id"]})
        for disk in (extra, {**self.disk, "instances": ["i-other"]}, {**self.disk, "tags": project_tags("other")}):
            with self.subTest(disk=disk):
                warnings = self.inventory([self.machine], [disk])["warnings"]
                self.assertIn(disk["id"], warnings[0])
        self.sessions["bench"]["root_volume_id"] = "vol-before"
        warnings = self.inventory([self.machine], [self.disk])["warnings"]
        self.assertIn("vol-before", warnings[0])
        self.assertIn("vol-known", warnings[1])

    def test_same_session_tag_never_hides_an_additional_instance(self):
        extra = {**self.machine, "id": "i-second"}
        inventory = self.inventory([self.machine, extra], [self.disk])
        self.assertEqual(inventory["sessions"], self.sessions)
        self.assertEqual(len(inventory["warnings"]), 1)
        self.assertIn("i-second", inventory["warnings"][0])
        self.assertIn("i-known", self.inventory([], [])["warnings"][0])

    def test_mismatched_tags_or_duplicate_local_ids_cannot_claim_a_machine(self):
        for tags in (project_tags("other"), project_tags("bench", "unexpected"), [{"Key": "Project", "Value": PROJECT}]):
            with self.subTest(tags=tags):
                inventory = self.inventory([{**self.machine, "tags": tags}], [])
                self.assertTrue(inventory["sessions"]["bench"]["inventory_conflict"])
                self.assertIn("i-known", inventory["warnings"][-1])
        self.sessions["other"] = self.sessions["bench"].copy()
        inventory = self.inventory([self.machine], [])
        self.assertTrue(all(record["inventory_conflict"] for record in inventory["sessions"].values()))
        self.assertNotIn("inventory_conflict", self.sessions["bench"])

    def test_unavailable_instance_lookup_preserves_disks_and_escapes_tag_text(self):
        self.disk["tags"] = project_tags("bench\n\033[2J")
        warnings = self.inventory(None, [self.disk])["warnings"]
        self.assertIn("vol-known", warnings[0])
        self.assertNotIn("\n", warnings[0])
        self.assertNotIn("\033", warnings[0])


class SessionOverviewTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        aws = self.root / "aws"
        aws.write_text(AWS)
        aws.chmod(0o700)
        curl = self.root / "curl"
        curl.write_text("#!/usr/bin/env bash\nexit 1\n")
        curl.chmod(0o700)
        self.requests = self.root / "requests.jsonl"
        self.instances = [
            {"id": "i-spot", "state": "running", "type": "c9gd.medium", "market": "spot", "cores": 1, "threads": 1},
            {"id": "i-demand", "state": "pending", "type": "c8i.large", "market": None, "cores": 1, "threads": 2},
            {"id": "i-stopped", "state": "stopped", "type": "c8i.large", "market": None, "cores": 1, "threads": 2},
        ]
        self.responses = {
            "sts get-caller-identity": {"Account": "123456789012"},
            "configure get": "us-east-2",
            "ec2 describe-volumes": [],
            "ec2 describe-spot-price-history": [
                {"type": "c9gd.medium", "zone": "us-east-2a", "price": "0.06"},
                {"type": "c9gd.medium", "zone": "us-east-2b", "price": "0.01"},
            ],
        }
        shared = {
            "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2a", "deadline_unix": 4102444800,
            "additional_prices": {"disk_hourly_usd": "0.002150537634408602150537634409", "ipv4_hourly_usd": "0.005"},
        }
        self.hardware = {
            "c9gd.medium": {
                "type": "c9gd.medium", "architectures": ["arm64"], "metal": False, "vcpus": 1,
                "memory": 2048, "processor": "AWS Graviton5",
            },
            "c8i.large": {
                "type": "c8i.large", "architectures": ["x86_64"], "metal": False, "vcpus": 2,
                "memory": 4096, "processor": "Intel Xeon",
            },
        }
        self.sessions = {
            "spot-bench": {**shared, "instance_id": "i-spot", "instance_type": "c9gd.medium", "market": "spot", "hourly_price_usd": "0.1"},
            "demand-bench": {**shared, "instance_id": "i-demand", "instance_type": "c8i.large", "market": "on-demand", "hourly_price_usd": "0.2"},
            "stopped-bench": {**shared, "instance_id": "i-stopped", "instance_type": "c8i.large", "market": "on-demand", "hourly_price_usd": "0.2"},
        }

    def run_overview(self, sessions, *, succeeds=True):
        self.requests.unlink(missing_ok=True)
        instances = [
            {**instance, "tags": project_tags(name, session.get("image", {}).get("build_id")), "zone": "us-east-2a"}
            for name, session in sessions.items() for instance in self.instances if session.get("instance_id") == instance["id"]
        ]
        responses = {"ec2 describe-instances": instances, **self.responses}
        result = subprocess.run(
            [
                "ansible-playbook", "-i", "inventory/benchmark.yml", "playbooks/overview.yml", "-e",
                json.dumps({
                    "bench_known_sessions": sessions, "bench_aws_profile": "test-profile", "bench_infra_dir": str(self.root),
                    "bench_aws_reads_script": str(INFRA / "scripts/aws-reads.sh"),
                }),
            ],
            cwd=ANSIBLE, text=True, capture_output=True,
            env={
                **os.environ,
                "ANSIBLE_CONFIG": str(ANSIBLE / "ansible.cfg"),
                "ANSIBLE_NOCOLOR": "1",
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "TEST_AWS_REQUESTS": str(self.requests),
                "TEST_AWS_RESPONSES": json.dumps(responses),
            },
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, succeeds, output)
        return output

    def aws_requests(self):
        if not self.requests.exists():
            return []
        return [json.loads(request) for request in self.requests.read_text().splitlines()]

    def operations(self):
        return [" ".join(request[:2]) for request in self.aws_requests()]

    def save_hardware(self, name, instance_type):
        directory = self.root / ".sessions" / name
        directory.mkdir(parents=True)
        (directory / "hardware.json").write_text(json.dumps(self.hardware[instance_type]))

    def assert_hardware_line(self, output, name, details):
        lines = output.splitlines()
        row = next(index for index, line in enumerate(lines) if line.startswith(name + " "))
        self.assertRegex(lines[row + 1], rf"^ +{details} · PMU: (full|full support unconfirmed)$")

    def test_empty_checkout_still_checks_ec2(self):
        output = self.run_overview({})
        self.assertNotIn("None", output.splitlines())
        self.assertIn("EC2 INVENTORY · 123456789012 · us-east-2", output)
        self.assertIn("No sessions recorded in this checkout.", output)
        self.assertNotIn("── COMBINED HOURLY COST", output)
        self.assertEqual(self.operations(), INVENTORY_REQUESTS)
        for request in self.aws_requests()[2:]:
            self.assertEqual(request[request.index("--region") + 1], "us-east-2")
            self.assertEqual(request[request.index("--filters") + 1:request.index("--query")], [f"Name=tag:Project,Values={PROJECT}"])
            self.assertNotIn("--no-paginate", request)

    def test_tagged_resources_without_local_state_are_reported_by_id(self):
        self.responses["ec2 describe-instances"] = [
            {**self.instances[0], "tags": project_tags("lost"), "zone": "us-east-2a"},
            {**self.instances[1], "state": "terminated", "tags": project_tags("gone"), "zone": "us-east-2a"},
            {**self.instances[2], "tags": project_tags("ami-builder-x86-abc123def456", "abc123def456"), "zone": "us-east-2b"},
        ]
        self.responses["ec2 describe-volumes"] = [
            {"id": "vol-alone", "size": 32, "state": "available", "instances": [], "zone": "us-east-2a", "tags": project_tags("lost")},
        ]
        output = self.run_overview({})
        self.assertIn("AWS RESOURCES TO CHECK", output)
        self.assertIn("Instance i-spot · running · c9gd.medium · us-east-2a", output)
        self.assertIn("Builder i-stopped · stopped · c8i.large · us-east-2b", output)
        self.assertIn("abc123def456", output)
        self.assertIn("Disk vol-alone · available · 32 GiB", output)
        self.assertIn("detached", output)
        self.assertNotIn("i-demand", output)
        self.assertNotIn("No sessions recorded", output)
        self.assertNotIn("make down", output)
        self.assertEqual(self.operations(), INVENTORY_REQUESTS)

    def test_matching_partial_builder_still_reports_the_unconfirmed_deadline(self):
        name, build_id = "ami-builder-x86-abc123def456", "abc123def456"
        self.responses["ec2 describe-instances"] = [
            {**self.instances[2], "tags": project_tags(name, build_id), "zone": "us-east-2a"},
        ]
        hint = {key: value for key, value in self.sessions["stopped-bench"].items() if key != "deadline_unix"}
        hint["image"] = {"mode": "builder", "build_id": build_id}
        output = self.run_overview({name: {"instance_hint": hint}})
        self.assertIn("TEMPORARY IMAGE BUILDERS", output)
        self.assertIn("i-stopped", output)
        self.assertIn("Incomplete launch", output)
        self.assertIn("stopped", output)
        self.assertNotIn("AWS RESOURCES TO CHECK", output)

    def test_terminated_builder_with_a_pending_capture_only_needs_image_recovery(self):
        name, build_id = "ami-builder-x86-abc123def456", "abc123def456"
        self.responses["ec2 describe-instances"] = [
            {**self.instances[2], "state": "terminated", "tags": project_tags(name, build_id), "zone": "us-east-2a"},
        ]
        hint = {"instance_id": "i-stopped", "image": {"mode": "builder", "build_id": build_id}}
        output = self.run_overview({name: {"instance_hint": hint, "needs_recovery": True, "operation": "Pending AMI"}})
        self.assertIn("terminated", output)
        self.assertIn("make bootstrap", output)
        self.assertNotIn("Incomplete launch", output)
        self.assertNotIn("make status ARGS", output)
        self.assertNotIn("None", output.splitlines())

    def test_failed_describe_preserves_visible_resources_without_claiming_a_clean_account(self):
        self.responses["ec2 describe-volumes"] = {"error": "AccessDenied"}
        self.responses["ec2 describe-instances"] = [{**self.instances[0], "zone": "us-east-2a", "tags": project_tags("missing")}]
        output = self.run_overview({}, succeeds=False)
        self.assertIn("i-spot", output)
        self.assertIn("AWS inventory is incomplete", output)
        self.assertIn("AccessDenied", output)
        self.assertNotIn("No sessions recorded", output)

    def test_incomplete_aws_query_reports_the_known_session_and_detached_disk(self):
        self.responses["ec2 describe-instances"] = {"error": "AccessDenied"}
        self.responses["ec2 describe-volumes"] = [
            {"id": "vol-found", "size": 20, "state": "available", "instances": [], "zone": "us-east-2a", "tags": []},
        ]
        output = self.run_overview({"demand-bench": self.sessions["demand-bench"]}, succeeds=False)
        self.assertRegex(output, r"demand-bench\s+c8i.large\s+On-Demand\s+us-east-2a\s+unknown")
        self.assertIn("vol-found", output)
        self.assertIn("AccessDenied", output)

    def test_overview_does_not_undercount_unknown_resources(self):
        self.responses["ec2 describe-volumes"] = [
            {"id": "vol-alone", "size": 20, "state": "available", "zone": "us-east-2a", "instances": [], "tags": []},
        ]
        output = self.run_overview({"demand-bench": self.sessions["demand-bench"]})
        self.assertIn("vol-alone", output)
        self.assertIn("Estimated unavailable · Maximum unavailable", output)

    def test_overview_reports_deleting_volumes_without_hiding_session_costs(self):
        self.save_hardware("demand-bench", "c8i.large")
        self.responses["ec2 describe-volumes"] = [
            {"id": "vol-deleting", "size": 20, "state": "deleting", "zone": "us-east-2a", "instances": [], "tags": []},
        ]
        output = self.run_overview({"demand-bench": self.sessions["demand-bench"]})
        self.assertIn("EBS volumes AWS is deleting · vol-deleting", output)
        self.assertIn("Estimated $0.2072 · Maximum $0.2072", output)
        self.assertNotIn("AWS RESOURCES TO CHECK", output)

    def test_stopped_builders_are_separate_and_their_disks_still_count(self):
        name, build_id = "ami-builder-x86-abc123def456", "abc123def456"
        builder = {**self.sessions["stopped-bench"], "image": {"mode": "builder", "build_id": build_id}, "operation": "Preparing · PID 42"}
        output = self.run_overview({name: builder, "demand-bench": self.sessions["demand-bench"]})
        self.assertLess(output.index("demand-bench"), output.index("TEMPORARY IMAGE BUILDERS"))
        self.assertLess(output.index("TEMPORARY IMAGE BUILDERS"), output.index(name))
        self.assertIn("Preparing · PID 42", output)
        self.assertIn("i-stopped", output)
        self.assertIn(f"make down ARGS='--name {name}'", output)
        self.assertIn("Estimated $0.2093", output)

    def test_one_on_demand_session_skips_spot_prices(self):
        self.save_hardware("demand-bench", "c8i.large")
        output = self.run_overview({"demand-bench": self.sessions["demand-bench"]})
        self.assertRegex(output, r"demand-bench\s+c8i.large\s+On-Demand\s+us-east-2a\s+pending")
        self.assertIn("Estimated $0.2072 · Maximum $0.2072", output)
        self.assertEqual(self.operations(), INVENTORY_REQUESTS)

    def test_combined_estimate_uses_the_spot_zone_and_only_bills_disk_when_stopped(self):
        for name, session in self.sessions.items():
            self.save_hardware(name, session["instance_type"])
        output = self.run_overview(self.sessions)
        self.assertRegex(output, r"spot-bench\s+c9gd.medium\s+Spot\s+us-east-2a\s+running")
        self.assertRegex(output, r"stopped-bench\s+c8i.large\s+On-Demand\s+us-east-2a\s+stopped\s+-\s+\$0\.0022\s+\$0\.0022")
        self.assert_hardware_line(output, "spot-bench", "AWS Graviton5 · arm64 · 1 vCPU · 2 GiB RAM")
        self.assert_hardware_line(output, "demand-bench", "Intel Xeon · x86_64 · 2 vCPUs · 4 GiB RAM")
        self.assert_hardware_line(output, "stopped-bench", "Intel Xeon · x86_64 · 2 vCPUs · 4 GiB RAM")
        self.assertLess(output.index("stopped-bench"), output.index("── COMBINED HOURLY COST"))
        self.assertIn("Estimated $0.2765 · Maximum $0.3165", output)
        self.assertIn("Includes ~$0.0165 for disk and public IPv4", output)
        self.assertEqual(self.operations(), [*INVENTORY_REQUESTS, "ec2 describe-spot-price-history"])
        prices = next(request for request in self.aws_requests() if request[:2] == ["ec2", "describe-spot-price-history"])
        self.assertEqual(prices[prices.index("--region") + 1], "us-east-2")
        self.assertEqual(prices[prices.index("--instance-types") + 1:prices.index("--product-descriptions")], ["c9gd.medium"])

    def test_hardware_lookups_only_request_missing_instance_types(self):
        self.save_hardware("spot-bench", "c9gd.medium")
        spec = self.hardware["c8i.large"]
        self.responses.update({
            "ec2 describe-instance-types": [{key: value for key, value in spec.items() if key != "processor"}],
            "pricing get-products": {"PriceList": [json.dumps({"product": {"attributes": {
                "instanceType": spec["type"], "physicalProcessor": spec["processor"],
            }}})]},
        })
        output = self.run_overview(self.sessions)
        self.assert_hardware_line(output, "spot-bench", "AWS Graviton5 · arm64 · 1 vCPU · 2 GiB RAM")
        self.assert_hardware_line(output, "demand-bench", "Intel Xeon · x86_64 · 2 vCPUs · 4 GiB RAM")
        self.assert_hardware_line(output, "stopped-bench", "Intel Xeon · x86_64 · 2 vCPUs · 4 GiB RAM")
        descriptions = [request for request in self.aws_requests() if request[:2] == ["ec2", "describe-instance-types"]]
        prices = [request for request in self.aws_requests() if request[:2] == ["pricing", "get-products"]]
        self.assertEqual(len(descriptions), 1)
        self.assertEqual(descriptions[0][descriptions[0].index("--instance-types") + 1:], ["c8i.large"])
        self.assertEqual(len(prices), 1)
        filters = json.loads(prices[0][prices[0].index("--filters") + 1])
        self.assertEqual([item["Value"] for item in filters if item["Field"] == "instanceType"], ["c8i.large"])

    def test_hardware_lookup_failure_preserves_time_and_costs(self):
        self.responses["ec2 describe-instance-types"] = {"error": "AccessDenied"}
        output = self.run_overview({"demand-bench": self.sessions["demand-bench"]})
        self.assertRegex(output, (
            r"demand-bench\s+c8i\.large\s+On-Demand\s+us-east-2a\s+pending"
            r"\s+\d+:\d\d:\d\d\s+\$0\.2072\s+\$0\.2072"
        ))
        self.assertIn("Estimated $0.2072 · Maximum $0.2072", output)
        self.assertIn("ec2 describe-instance-types", self.operations())
        self.assertNotIn("PMU:", output)

    def test_incomplete_and_invalid_sessions_omit_saved_hardware(self):
        self.save_hardware("incomplete-bench", "c8i.large")
        self.save_hardware("invalid-bench", "c9gd.medium")
        output = self.run_overview({"incomplete-bench": {}, "invalid-bench": {"invalid": True}})
        self.assertRegex(output, r"incomplete-bench +(?:- +){3}incomplete")
        self.assertRegex(output, r"invalid-bench +(?:- +){3}invalid state")
        self.assertNotIn("PMU:", output)
        self.assertEqual(self.operations(), INVENTORY_REQUESTS)

    def test_missing_spot_prices_leave_the_maximum_available(self):
        self.responses["ec2 describe-spot-price-history"] = []
        output = self.run_overview(self.sessions)
        self.assertIn("Estimated unavailable · Maximum $0.3165", output)

    def test_missing_additional_prices_do_not_undercount_a_mixed_group(self):
        del self.sessions["demand-bench"]["additional_prices"]
        output = self.run_overview(self.sessions)
        self.assertIn("Estimated unavailable · Maximum unavailable", output)
        self.assertIn("Disk + public IPv4 cost unavailable", output)
        self.assertIn("$0.0672", output)

    def test_overview_recovers_missing_prices_once_for_different_disk_sizes(self):
        for name, session in self.sessions.items():
            self.save_hardware(name, session["instance_type"])
            session["root_volume_size_gib"] = 20 if name == "spot-bench" else 32
            del session["additional_prices"]
        self.responses.update({
            "pricing get-products AmazonEC2": price_list(("USE2-EBS:VolumeUsage.gp3", "GB-Mo", "0.08")),
            "pricing get-products AmazonVPC": price_list(("USE2-PublicIPv4:InUseAddress", "Hrs", "0.005")),
        })
        output = self.run_overview(self.sessions)
        self.assertNotIn("unavailable", output)
        self.assertRegex(output, r"spot-bench\s+.*\$0\.067[2-4]\s+\$0\.107[2-4]")
        self.assertRegex(output, r"stopped-bench\s+.*\$0\.003[4-8]\s+\$0\.003[5-9]")
        self.assertEqual(self.operations().count("pricing get-products"), 2)

    def test_stopped_and_terminated_sessions_only_need_the_stopped_disk_price(self):
        self.instances[0]["state"] = "terminated"
        del self.sessions["spot-bench"]["additional_prices"]
        stopped = self.sessions["stopped-bench"]
        stopped["additional_prices"] = {"disk_hourly_usd": "0.00215", "ipv4_hourly_usd": None}
        output = self.run_overview({"stopped-bench": stopped, "spot-bench": self.sessions["spot-bench"]})
        self.assertIn("Estimated $0.0022 · Maximum $0.0022", output)
        self.assertIn("Includes ~$0.0022 for disk.", output)

    def test_missing_region_stops_before_listing_instances(self):
        self.responses["configure get"] = ""
        output = self.run_overview(self.sessions, succeeds=False)
        self.assertIn("The AWS profile 'test-profile' has no region.", output)
        self.assertEqual(self.operations(), ["sts get-caller-identity", "configure get"])

    def test_project_quota_usage_counts_active_standard_instances_per_market(self):
        pattern = r"^(?:c|m)[0-9]"
        instances = self.instances + [
            {"id": "i-gpu", "state": "running", "type": "g6.xlarge", "market": "spot", "cores": 2, "threads": 2},
            {"id": "i-spot-2", "state": "pending", "type": "m8g.large", "market": "spot", "cores": 2, "threads": 1},
            {"id": "i-block", "state": "running", "type": "c8i.large", "market": "capacity-block", "cores": 1, "threads": 2},
        ]
        self.assertEqual(machines.bench_standard_usage(instances, pattern), {"spot": 3, "on-demand": 2})
        del instances[0]["cores"]
        self.assertEqual(machines.bench_standard_usage(instances, pattern), {"spot": None, "on-demand": 2})
        self.assertEqual(machines.bench_standard_usage(None, pattern), {"spot": None, "on-demand": None})
