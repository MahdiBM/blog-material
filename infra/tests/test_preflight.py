import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from infra.ansible.builder import PROGRESS_MARKER
from infra.tests.test_offers import price_list


ANSIBLE = Path(__file__).resolve().parents[1] / "ansible"
AWS = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

operation = sys.argv[2]
responses = json.loads(os.environ["TEST_RESPONSES"])
if operation == "describe-instances" and "--instance-ids" in sys.argv and "termination" in responses:
    operation = "termination"
if operation == "describe-images" and "--image-ids" in sys.argv:
    operation = "describe-images by ID"
if operation == "get-products":
    service = sys.argv[sys.argv.index("--service-code") + 1]
    if any("Storage Snapshot" in argument for argument in sys.argv):
        operation += " snapshots"
    elif any("marketoption" in argument for argument in sys.argv) and "get-products on-demand" in responses:
        operation += " on-demand"
    elif operation + " " + service in responses:
        operation += " " + service
for fragment in json.loads(os.environ["TEST_AWS_ARGUMENTS"]).get(operation, []):
    if not any(fragment in argument for argument in sys.argv[3:]):
        sys.exit("Missing AWS argument: " + fragment)
if operation not in responses:
    sys.exit("Unexpected AWS call: " + operation)
response = responses[operation]
if operation == "get-parameter":
    parameter = sys.argv[sys.argv.index("--name") + 1]
    response = response[parameter.split("/current/")[1].split("/")[0]]
if operation == "describe-images by ID":
    response = response[sys.argv[sys.argv.index("--image-ids") + 1]]
if "--quota-code" in sys.argv and isinstance(response, dict):
    quota_code = sys.argv[sys.argv.index("--quota-code") + 1]
    response = response.get(quota_code, response)
if isinstance(response, dict) and "by-id" in response:
    direct = any(argument.startswith("Name=instance-id,") for argument in sys.argv)
    response = response["by-id" if direct else "scoped"]
if isinstance(response, dict) and "then" in response:
    marker = Path(__file__).with_name(operation + ".called")
    response = response["then" if marker.exists() else "first"]
    marker.touch()
if isinstance(response, dict) and "error" in response:
    sys.exit(response["error"])
print(response if isinstance(response, str) else json.dumps(response))
"""
CAPACITY_ERROR = (
    "Error: creating EC2 Instance: operation error EC2: RunInstances, "
    "exceeded maximum number of attempts, 3, api error Server.InsufficientInstanceCapacity: test 192.0.2.1"
)


class AwsReadTests(unittest.TestCase):
    AWS = r"""#!/usr/bin/env bash

set -Eeuo pipefail
shopt -s nullglob
IFS=$'\n\t'

readonly workspace="${TEST_AWS_DIRECTORY:?missing AWS test directory}"
printf '%s\0' "$@" > "$workspace/call-$$"

if [[ -n ${AWS_PAGER-unset} || ${AWS_CLI_AUTO_PROMPT-} != off ]]; then
  printf 'AWS CLI must run without paging or prompts.\n' >&2
  exit 1
fi

if [[ ${TEST_AWS_BARRIER:?missing AWS test barrier setting} == 1 ]]; then
  : > "$workspace/active-$$"
  trap 'rm -f -- "$workspace/active-$$"' EXIT
  readonly deadline=$((SECONDS + 5))
  while :; do
    active_calls=("$workspace"/active-*)
    if (( ${#active_calls[@]} > 4 )); then
      printf 'More than four concurrent AWS calls.\n' >&2
      exit 1
    fi
    if [[ -f "$workspace/barrier" ]] || (( ${#active_calls[@]} == 4 )); then
      : > "$workspace/barrier"
      break
    fi
    if (( SECONDS >= deadline )); then
      printf 'Expected four concurrent AWS calls.\n' >&2
      exit 1
    fi
    sleep 0.01
  done
fi

case "${4-}" in
  denied)
    printf 'fallback output\n'
    printf 'AccessDenied\r\n' >&2
    exit 254
    ;;
  missing)
    printf 'An error occurred (ResourceNotFoundException)\n' >&2
    exit 254
    ;;
  similar-error)
    printf 'fallback output\n'
    printf 'ResourceNotFoundException without an AWS error code\n' >&2
    exit 254
    ;;
  stdout-error)
    printf 'first error detail\n'
    exit 2
    ;;
  *)
    printf '%s\r\n\r\n' "${4-}"
    ;;
esac
"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        aws = self.root / "aws"
        aws.write_text(self.AWS)
        aws.chmod(0o700)

    def run_batch(self, queries, *, barrier=False, **options):
        return subprocess.run(
            [ANSIBLE.parent / "scripts/aws-reads.sh"],
            input=json.dumps({"queries": queries, **options}), text=True, capture_output=True, timeout=15,
            env={
                **os.environ,
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "TEST_AWS_DIRECTORY": str(self.root),
                "TEST_AWS_BARRIER": "1" if barrier else "0",
                "AWS_PAGER": "less",
                "AWS_CLI_AUTO_PROMPT": "on",
            },
        )

    def test_reads_overlap_and_stay_paired_with_their_requests(self):
        queries = {
            f"read-{index}": ["ec2", "describe-instances", "--region", f"test-{index}",
                              "--filters", "Name=tag:Name,Values='with space\tand\nnewline'", "", "*"]
            for index in range(8)
        }

        result = self.run_batch(queries, barrier=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            name: {"rc": 0, "stdout": command[3], "stderr": ""} for name, command in queries.items()
        })
        self.assertCountEqual(
            [call.read_bytes().decode().split("\0")[:-1] for call in self.root.glob("call-*")],
            queries.values(),
        )

    def test_rejects_invalid_commands_before_starting_any_reads(self):
        for command in (["ec2", "run-instances"], ["iam", "describe-instances"], ["ec2", "describe-instances", 1]):
            with self.subTest(command=command):
                result = self.run_batch({"instances": ["ec2", "describe-instances"], "other": command})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Expected an AWS read for other.", result.stderr)
                self.assertEqual(list(self.root.glob("call-*")), [])

    def test_optional_and_missing_reads_keep_their_error_results(self):
        result = self.run_batch({
            "optional": ["pricing", "get-products", "--service-code", "denied"],
            "missing": ["scheduler", "list-schedules", "--group-name", "missing"],
        }, optional=["optional"], allow_missing=["missing"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "optional": {"rc": 254, "stdout": "fallback output", "stderr": "AccessDenied"},
            "missing": {"rc": 254, "stdout": "", "stderr": "An error occurred (ResourceNotFoundException)"},
        })

    def test_reports_the_first_required_failure_in_query_order(self):
        result = self.run_batch({
            "optional": ["pricing", "get-products", "--service-code", "denied"],
            "z-first": ["ec2", "describe-instances", "--region", "stdout-error"],
            "a-second": ["iam", "get-role", "--role-name", "denied"],
        }, optional=["optional"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "AWS ec2 describe-instances failed.\nfirst error detail\n")

    def test_missing_requires_the_literal_aws_error_code(self):
        result = self.run_batch({
            "group": ["scheduler", "list-schedules", "--group-name", "similar-error"],
        }, allow_missing=["group"])
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            result.stderr,
            "AWS scheduler list-schedules failed.\nResourceNotFoundException without an AWS error code\n",
        )

    def test_empty_batch(self):
        result = self.run_batch({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})
        self.assertEqual(list(self.root.glob("call-*")), [])


class PreflightTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        aws = self.root / "aws"
        aws.write_text(AWS)
        aws.chmod(0o700)
        self.expected_arguments = {}
        self.responses = {
            "get-caller-identity": {"Account": "123456789012"},
            "get": "us-east-2",
            "get-resources": [],
        }

    def run_playbook(self, playbook, *, succeeds, session="default", **variables):
        result = subprocess.run(
            [
                "ansible-playbook", "-i", "inventory/benchmark.yml", str(playbook),
                "-e", json.dumps({"bench_terraform_dir": str(self.root), "bench_config_file": str(self.root / "config.json"),
                                  "bench_ansible_dir": str(ANSIBLE), "bench_aws_reads_script": str(ANSIBLE.parent / "scripts/aws-reads.sh"),
                                  **variables}),
            ],
            cwd=ANSIBLE, text=True, capture_output=True,
            env={
                **os.environ,
                "ANSIBLE_CONFIG": str(ANSIBLE / "ansible.cfg"),
                "ANSIBLE_NOCOLOR": "1",
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "TEST_RESPONSES": json.dumps(self.responses),
                "TEST_AWS_ARGUMENTS": json.dumps(self.expected_arguments),
                "BENCH_SESSION_NAME": session,
                "TF_WORKSPACE": session,
            },
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, succeeds, output)
        return output

    def test_session_settings_and_saved_toolchain_pins_reach_setup(self):
        config = self.root / "config.json"
        config.write_bytes((ANSIBLE.parent / "config.json").read_bytes())
        (self.root / "config.local.json").write_text(json.dumps({
            "bootstrap": {"alerts_email": "private@example.org"},
            "root_volume_size_gib": 32, "additional_swift_toolchains": ["6.3"],
        }))
        playbook = self.root / "settings.yml"
        playbook.write_text(f"""
- hosts: localhost
  connection: local
  gather_facts: false
  tasks:
    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/read-config.yml
      vars:
        read_config_require_email: true
    - ansible.builtin.assert:
        that:
          - bench_root_volume_size_gib == 32
          - "'alerts_email' not in bench_config and 'ami_builder_instance_types' not in bench_config"
          - bench_swift_version == ''
          - bench_swiftly_version == ''
          - bench_swiftly_sha256 == ''
    - ansible.builtin.set_fact:
        bench_session_outputs:
          image:
            swift_version: '6.2.3'
            swiftly_version: '1.0.2'
    - ansible.builtin.assert:
        that:
          - bench_swift_version == '6.2.3'
          - bench_swiftly_version == '1.0.2'
          - bench_swiftly_sha256 == ''
          - bench_additional_swift_toolchains == ['6.3']
    - ansible.builtin.set_fact:
        bench_builder: true
        bench_config: {{}}
        bench_session_outputs:
          image:
            swift_version: '6.2.3'
            swiftly_version: '1.0.2'
            swiftly_sha256: '{"c" * 64}'
    - ansible.builtin.assert:
        that:
          - bench_swift_version == '6.2.3'
          - bench_swiftly_version == '1.0.2'
          - bench_swiftly_sha256 == 'c' * 64
          - bench_additional_swift_toolchains == []
""")
        output = self.run_playbook(playbook, succeeds=True, bench_ansible_dir=str(ANSIBLE), bench_config_file=str(config),
                                   ansible_facts={"architecture": "aarch64"}, install_swift__version="7.8.9",
                                   install_swift__swiftly_version="2.3.4", install_swift__swiftly_sha256={"arm64": "a" * 64})
        self.assertNotIn("private@example.org", output)

    def test_disk_and_ipv4_pricing_before_launch(self):
        playbook = self.root / "estimate.yml"
        playbook.write_text(
            "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/read-config.yml\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/estimate-session-cost.yml\n"
            "      vars:\n"
            "        cost_inputs:\n"
            "          market: spot\n          instance_type: t3.micro\n          minutes: 180\n"
            "          availability_zone: us-east-2a\n          spot_hourly_price_usd: '0.0053'\n"
            "          hourly_price_usd: '0.0534'\n          root_volume_size_gib: '{{ bench_root_volume_size_gib }}'\n"
            "          deadline_unix: 1893456000\n"
            "    - ansible.builtin.debug:\n"
            "        msg: ['{{ bench_cost_summary }}', '{{ bench_alert_cost_summary }}']\n"
        )
        self.expected_arguments.update({
            "get-products AmazonEC2": ["us-east-1", "us-east-2", "volumeApiName", "gp3"],
            "get-products AmazonVPC": ["us-east-1", "us-east-2", "VPCPublicIPv4Address"],
        })
        self.responses.update({
            "get-products AmazonEC2": price_list(("USE2-EBS:VolumeUsage.gp3", "GB-Mo", "0.08")),
            "get-products AmazonVPC": price_list(("USE2-PublicIPv4:InUseAddress", "Hrs", "0.005")),
        })
        variables = {
            "bench_region": "us-east-2", "bench_infra_dir": str(self.root),
            "bench_ansible_dir": str(ANSIBLE), "cost_interruption": "<5%",
        }
        config = self.root / "config.json"
        settings = json.loads((ANSIBLE.parent / "config.json").read_text()) | {"root_volume_size_gib": 20}
        config.write_text(json.dumps(settings))
        output = self.run_playbook(playbook, succeeds=True, **variables)
        self.assertEqual(output.count("20 GiB gp3 disk ~$"), 2)
        self.assertRegex(output, r"Estimated\s+\$0\.0159\s+\$0\.0215\s+\$0\.0374")
        self.assertIn("Spot price when scheduled in us-east-2a: $0.0053/h", output)
        self.assertIn("surplus credits", output)
        self.assertNotIn("unavailable", output)

        (self.root / "config.local.json").write_text(json.dumps({
            "root_volume_size_gib": 32,
        }))
        output = self.run_playbook(playbook, succeeds=True, **variables)
        self.assertEqual(output.count("32 GiB gp3 disk ~$"), 2)
        self.assertRegex(output, r"Estimated\s+\$0\.0159\s+\$0\.0253\s+\$0\.0412")
        self.assertIn("Estimated $0.0412 (instance $0.0159, disk + public IPv4 $0.0253)", output)

        self.responses["get-products AmazonEC2"] = {"error": "AccessDenied"}
        output = self.run_playbook(playbook, succeeds=True, **variables)
        self.assertRegex(output, r"Estimated\s+\$0\.0159\s+unavailable\s+unavailable")
        self.assertIn("32 GiB gp3 disk unavailable · Public IPv4 $0.0050/h", output)
        self.assertIn("Could not read the gp3 price in us-east-2.", output)
        self.assertIn("AccessDenied", output)

    def test_launch_requires_project_images_even_when_ubuntu_is_available(self):
        ansible = self.root / "ansible"
        ansible.mkdir()
        (ansible / "ami.py").write_bytes((ANSIBLE / "ami.py").read_bytes())
        (ansible / "config.py").symlink_to(ANSIBLE / "config.py")
        (ansible / "roles").symlink_to(ANSIBLE / "roles")
        (ansible / "playbooks").symlink_to(ANSIBLE / "playbooks")
        config = ANSIBLE.parent / "config.json"
        (self.root / "config.json").write_bytes(config.read_bytes())
        release = json.loads(config.read_text())["ubuntu_release"]
        playbook = self.root / "select.yml"
        playbook.write_text(
            "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/select-image.yml\n"
        )
        image_id = "ami-1234567890abcdef0"
        image = {
            "ImageId": image_id, "OwnerId": "099720109477", "Architecture": "x86_64",
            "State": "available", "Public": True, "VirtualizationType": "hvm", "RootDeviceType": "ebs",
            "RootDeviceName": "/dev/sda1", "BootMode": "uefi-preferred",
            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 16}}],
        }
        arm = {**image, "ImageId": "ami-00000002", "Architecture": "arm64", "BootMode": "uefi"}
        self.responses.update({
            "describe-images": {"Images": []}, "describe-snapshots": {"Snapshots": []},
            "describe-instances": {"Reservations": []},
            "get-parameter": {"amd64": {"Parameter": {"Value": image_id}}, "arm64": {"Parameter": {"Value": arm["ImageId"]}}},
            "describe-images by ID": {image_id: {"Images": [image]}, arm["ImageId"]: {"Images": [arm]}},
        })
        self.expected_arguments.update({
            "get-parameter": ["us-east-2", "mahdibm-materials", f"/aws/service/canonical/ubuntu/server/{release}/stable/current/"],
            "describe-images by ID": ["--image-ids", "us-east-2"],
        })
        output = self.run_playbook(
            playbook, succeeds=False, bench_account_id="123456789012", bench_region="us-east-2",
            bench_ansible_dir=str(ansible), up_architecture="x86_64",
        )
        self.assertIn("x86_64 · No project AMI is available.", output)
        self.assertIn("arm64 · No project AMI is available.", output)
        self.assertIn("Run `make bootstrap`", output)

    def test_resume_verifies_the_original_image_and_firmware_without_a_fresh_lookup(self):
        playbook = self.root / "boot.yml"
        playbook.write_text(
            "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/check-boot.yml\n"
        )
        pinned = {"id": "ami-00000001", "boot_mode": "uefi-preferred", "mode": "ami"}
        session = {"instance_id": "i-00000001", "image": {"mode": "ami", "id": pinned["id"]}}
        arguments = {
            "up_resume": True, "bench_region": "us-east-2", "bench_hardware": {"boot_modes": ["legacy-bios"]},
            "bench_session_outputs": session, "bench_saved_vars": {"image": pinned},
        }
        self.expected_arguments["describe-instances"] = ["i-00000001", "CurrentInstanceBootMode"]
        for image, mode, succeeds in ((pinned["id"], "legacy-bios", True), ("ami-00000002", "legacy-bios", False),
                                      (pinned["id"], "uefi", False)):
            with self.subTest(image=image, mode=mode):
                self.responses["describe-instances"] = {"id": image, "mode": mode}
                output = self.run_playbook(playbook, succeeds=succeeds, **arguments)
                self.assertIn("Verify the selected AMI" if succeeds else "Expected ami-00000001", output)
        arguments["bench_saved_vars"] = {}
        self.assertIn("Missing saved image", self.run_playbook(playbook, succeeds=False, **arguments))
        arguments["bench_saved_vars"] = {"image": {**pinned, "mode": "stock"}}
        self.assertIn("Missing saved image", self.run_playbook(playbook, succeeds=False, **arguments))

    def test_builder_selection_requires_approved_hardware_and_price(self):
        playbook = self.root / "builder.yml"
        playbook.write_text(
            "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/select-image.yml\n"
            "    - ansible.builtin.debug:\n        msg: '{{ up_image.id }}'\n"
        )
        image_id = "ami-1234567890abcdef0"
        build = {
            "architecture": "arm64", "hourly_price_usd": "0.0723",
            "image": {"id": image_id, "mode": "builder", "root_volume_size_gib": 16, "boot_mode": "uefi"},
        }
        for price, metal, burstable, size, modes, error in (
            ("0.0723", False, False, 16, ["uefi"], None),
            ("0.0724", False, False, 16, ["uefi"], "builder specifications or price changed"),
            ("0.0723", True, False, 16, ["uefi"], "builder specifications or price changed"),
            ("0.0723", False, True, 16, ["uefi"], "builder specifications or price changed"),
            ("0.0723", False, False, 15, ["uefi"], "requires a root disk of at least 16 GiB"),
            ("0.0723", False, False, 16, None, "c7g.large supports no known boot modes"),
            ("0.0723", False, False, 16, ["legacy-bios"], "c7g.large supports legacy-bios"),
        ):
            with self.subTest(price=price, metal=metal, burstable=burstable, size=size, modes=modes):
                output = self.run_playbook(
                    playbook, succeeds=error is None, bench_builder=True, bench_build=build,
                    bench_hardware={"metal": metal, "boot_modes": modes}, bench_root_volume_size_gib=size,
                    up_instance_type="c7g.large", up_architecture="arm64", up_burstable=burstable, up_hourly_price_usd=price,
                )
                self.assertIn(error or image_id, output)

    def test_boot_verifies_the_instance_image_and_actual_firmware(self):
        playbook = self.root / "boot.yml"
        playbook.write_text(
            "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/check-boot.yml\n"
        )
        instance_id = "i-00000000000000001"
        image_id = "ami-1234567890abcdef0"
        self.expected_arguments["describe-instances"] = ["--instance-ids", instance_id, "CurrentInstanceBootMode", "us-east-2"]
        for expected, actual, supported, reported_image, succeeds in (
            ("uefi-preferred", "legacy-bios", ["legacy-bios"], image_id, True),
            ("uefi-preferred", "uefi", ["legacy-bios", "uefi"], image_id, True),
            ("uefi", "legacy-bios", ["legacy-bios", "uefi"], image_id, False),
            ("uefi-preferred", "uefi", ["legacy-bios"], image_id, False),
            ("uefi", "uefi", ["uefi"], "ami-00000000000000001", False),
        ):
            with self.subTest(expected=expected, actual=actual, reported_image=reported_image):
                self.responses["describe-instances"] = {"id": reported_image, "mode": actual}
                output = self.run_playbook(
                    playbook, succeeds=succeeds, bench_region="us-east-2",
                    bench_session_outputs={"instance_id": instance_id}, bench_hardware={"boot_modes": supported},
                    up_image={"id": image_id, "boot_mode": expected, "mode": "ami"},
                )
                if not succeeds:
                    self.assertIn(f"Expected {image_id} ({expected})", output)
                    self.assertIn("instance may still be billable", output)

    def test_image_costs_uses_eligible_builders_and_confirmed_alerts(self):
        region = "us-west-2"
        account = "123456789012"
        email = "alerts@example.org"
        policy_id, policy = self.bootstrap_alerts(account, region, email)
        self.responses.update({
            "get-topic-attributes": {"Attributes": {"Policy": json.dumps({**policy, "Id": policy_id})}},
            "list-subscriptions-by-topic": ["other@example.org"],
            "describe-instance-type-offerings": ["c7i.large/us-west-2b", "c6i.large/us-west-2b", "c7g.large/us-west-2b"],
            "describe-instance-types": [
                {"type": "c7g.large", "architectures": ["arm64"], "metal": False, "burstable": False},
                {"type": "c6i.large", "architectures": ["x86_64"], "metal": False, "burstable": False},
            ],
            "describe-subnets": ["us-west-2b"],
            "get-products AmazonEC2": price_list(("USW2-EBS:VolumeUsage.gp3", "GB-Mo", "0.08")),
            "get-products AmazonVPC": price_list(("USW2-PublicIPv4:InUseAddress", "Hrs", "0.005")),
            "get-products snapshots": price_list(("USW2-EBS:SnapshotUsage", "GB-Mo", "0.05")),
        })
        products = []
        for instance, rate in (("c6i.large", "0.085"), ("c7g.large", "0.0723")):
            prices = json.loads(price_list((f"USW2-BoxUsage:{instance}", "Hrs", rate)))
            product = json.loads(prices["PriceList"][0])
            product["product"]["attributes"].update(instanceType=instance, operatingSystem="Linux", regionCode=region)
            products.append(json.dumps(product))
        self.responses["get-products on-demand"] = {"PriceList": products}
        self.expected_arguments.update({
            "get-topic-attributes": [f"arn:aws:sns:{region}:{account}:mahdibm-materials-alerts", region],
            "list-subscriptions-by-topic": [region, "starts_with(SubscriptionArn, 'arn:')"],
            "describe-instance-type-offerings": [region, "c7i.large", "c7g.large"],
            "describe-instance-types": ["--instance-types", "c6i.large", "c7g.large"],
            "describe-subnets": [region, "Name=default-for-az,Values=true"],
            "get-products on-demand": ["us-east-1", region, "c6i.large,c7g.large", "Linux", "OnDemand"],
            "get-products AmazonEC2": ["us-east-1", region, "volumeApiName", "gp3"],
            "get-products AmazonVPC": ["us-east-1", region, "VPCPublicIPv4Address"],
            "get-products snapshots": ["us-east-1", region, "Storage Snapshot"],
        })
        rates = self.root / "image-rates.json"
        variables = {
            "bench_account_id": account, "bench_region": region, "image_rates_file": str(rates),
            "ami_builder_instance_types": {"x86_64": ["c6i.large", "c7i.large"], "arm64": ["c7g.large"]},
        }
        images = {"image_architectures": ["x86_64", "arm64"]}
        output = self.run_playbook("playbooks/image-costs.yml", succeeds=False, **images, **variables)
        self.assertIn("no confirmed alerts subscription", output)
        self.assertIn("then retry `make bootstrap`", output)
        self.assertFalse(rates.exists())
        self.responses["list-subscriptions-by-topic"] = [email]
        self.run_playbook("playbooks/image-costs.yml", succeeds=True, **images, **variables)
        self.assertEqual(json.loads(rates.read_text()), {
            "builders": {
                "x86_64": {"instance_type": "c6i.large", "hourly_price_usd": "0.085"},
                "arm64": {"instance_type": "c7g.large", "hourly_price_usd": "0.0723"},
            },
            "snapshot": "0.05", "gp3_monthly_usd_per_gib": "0.08", "ipv4_hourly_usd": "0.005",
        })

        self.responses["describe-instance-types"][0]["architectures"] = ["x86_64"]
        output = self.run_playbook("playbooks/image-costs.yml", succeeds=False, **images, **variables)
        self.assertIn("Could not verify c7g.large as a non-burstable arm64 VM.", output)
        self.assertIn("image-costs.yml", output)

        self.responses = {"get-products snapshots": self.responses["get-products snapshots"]}
        self.run_playbook("playbooks/image-costs.yml", succeeds=True, image_architectures=[], **variables)
        self.assertEqual(json.loads(rates.read_text()), {"builders": {}, "snapshot": "0.05"})

    def test_status_without_local_state_suggests_how_to_start(self):
        output = self.run_playbook("playbooks/status.yml", succeeds=True)
        self.assertIn("No session recorded in this checkout", output)
        self.assertIn("make list-machines", output)

    def test_status_reports_billing_only_for_running_instances(self):
        session = {
            "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2a",
            "instance_id": "i-bench", "instance_type": "c9gd.medium", "public_ip": "192.0.2.1",
            "minutes": 120, "market": "on-demand", "hourly_price_usd": "0.0534",
            "deadline_unix": 1893459600, "deadline_calendar": "2030-01-01 01:00:00 UTC",
        }
        self.responses["get-schedule"] = {"error": "ResourceNotFoundException"}
        self.responses["get-products AmazonVPC"] = price_list(("USE2-PublicIPv4:InUseAddress", "Hrs", "0.005"))
        for state in ("running", "pending", "stopped", "terminated"):
            with self.subTest(state=state):
                self.responses["describe-instances"] = [state, None, None]
                output = self.run_playbook(
                    "playbooks/status.yml", succeeds=True, bench_session_exists=True,
                    bench_session_outputs=session, bench_session_dir=str(self.root), bench_seconds_left=3723,
                )
                self.assertLess(output.index("── SESSION DETAILS"), output.index("Session name:"))
                self.assertIn("── CURRENT HOURLY COST", output)
                if state in ("running", "pending"):
                    self.assertIn("── SCHEDULED SESSION COST · 2 h ──", output)
                    self.assertRegex(output, r"Estimated\s+\$0\.1068\s+unavailable\s+unavailable")
                    self.assertIn("Public IPv4 $0.0050/h", output)
                else:
                    self.assertNotIn("SESSION COST", output)
                    self.assertNotIn("$0.1068", output)
                    self.assertIn("gp3 disk only · unavailable" if state == "stopped" else "Terminated · $0.0000/h", output)
                self.assertIn("(01:00:00 UTC)", output)
                if state == "running":
                    self.assertRegex(output, r"── \d{4}-\d\d-\d\d \d\d:\d\d:\d\d \S+ \(\d\d:\d\d:\d\d UTC\) ──")
                    self.assertIn("UTC) ── The instance is up. You're still being billed for it.", output)
                    self.assertIn("Time left: 1h 2m 3s", output)
                else:
                    self.assertNotIn("being billed", output)

    def test_status_reads_hardware_for_an_older_session_then_uses_the_saved_details(self):
        session = {
            "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2a",
            "instance_id": "i-bench", "instance_type": "c8g.metal-24xl", "public_ip": "192.0.2.1",
            "minutes": 120, "market": "on-demand", "hourly_price_usd": "1.25",
            "deadline_unix": 1893459600, "deadline_calendar": "2030-01-01 01:00:00 UTC",
        }
        spec = {"type": session["instance_type"], "architectures": ["arm64"], "metal": True, "vcpus": 96, "memory": 196608}
        self.responses.update({
            "describe-instances": ["pending", None, None],
            "describe-instance-types": [spec],
            "get-products": {"PriceList": [json.dumps({"product": {"attributes": {
                "instanceType": spec["type"], "physicalProcessor": "AWS Graviton4",
            }}})]},
        })
        self.expected_arguments["describe-instance-types"] = ["--instance-types", spec["type"]]
        self.expected_arguments["get-products"] = [spec["type"]]
        for saved in (False, True):
            with self.subTest(saved=saved):
                if saved:
                    (self.root / "hardware.json").write_text(json.dumps({**spec, "processor": "AWS Graviton4"}))
                    del self.responses["describe-instance-types"], self.responses["get-products"]
                output = self.run_playbook(
                    "playbooks/status.yml", succeeds=True, bench_session_exists=True,
                    bench_session_outputs=session, bench_session_dir=str(self.root),
                )
                self.assertIn("AWS Graviton4 · arm64 · 96 vCPUs · 192 GiB RAM · PMU: full", output)
                self.assertLess(output.index("AWS Graviton4"), output.index("── SCHEDULED SESSION COST"))

    def test_pending_spot_session_shows_an_estimate_without_a_billing_notice(self):
        self.responses.update({"describe-instances": ["pending", None, None], "describe-spot-price-history": "0.0053"})
        self.expected_arguments["describe-spot-price-history"] = ["--availability-zone", "us-east-2c", "c9gd.medium"]
        output = self.run_playbook(
            "playbooks/status.yml", succeeds=True, bench_session_exists=True, bench_session_dir=str(self.root),
            bench_session_outputs={
                "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2c",
                "instance_id": "i-bench", "instance_type": "c9gd.medium", "public_ip": "192.0.2.1",
                "minutes": 120, "market": "spot", "hourly_price_usd": "0.0534",
                "additional_prices": {"disk_hourly_usd": "0.002150537634408602150537634409", "ipv4_hourly_usd": "0.005"},
                "deadline_unix": 1893459600, "deadline_calendar": "2030-01-01 01:00:00 UTC",
            },
            cost_interruption="unavailable", bench_seconds_left=3600,
        )
        self.assertRegex(output, r"Estimated\s+\$0\.0106\s+\$0\.0143\s+\$0\.0249")
        self.assertRegex(output, r"Maximum\s+\$0\.1068\s+\$0\.0144\s+\$0\.1212")
        self.assertIn("Estimated $0.0125/h · Maximum $0.0606/h (once running)", output)
        self.assertRegex(output, r"Spot\s+\$0\.0053/h\s+us-east-2c")
        self.assertNotIn("being billed", output)

    def test_down_checks_aws_before_reporting_cleanup(self):
        self.responses.update({"describe-instances": [], "describe-volumes": [], "list-schedules": []})
        self.expected_arguments.update({
            "describe-instances": ["Name=tag:Project,Values=mahdibm-materials", '[?!(Tags[?Key==`"mahdibm-materials-session-costs"`])]'],
            "describe-volumes": ["Name=tag:Project,Values=mahdibm-materials", '[?!(Tags[?Key==`"mahdibm-materials-session-costs"`])]'],
            "list-schedules": ["mahdibm-materials"],
        })
        output = self.run_playbook("playbooks/down.yml", succeeds=True, bench_session_dir=str(self.root / "session"))
        self.assertLess(output.index("Checking AWS for anything left behind"), output.index("── CLEANUP SUMMARY"))
        self.assertLess(output.index("── CLEANUP SUMMARY"), output.index("Session cleanup complete."))
        self.assertNotIn("Removing session resources", output)

    def test_down_reports_deleting_volumes_separately_from_cleanup_blockers(self):
        self.responses.update({"describe-instances": [], "list-schedules": []})
        self.expected_arguments["describe-volumes"] = ["Name=status,Values=creating,available,in-use,deleting"]
        directory = self.root / "session"
        for state in ("creating", "available", "in-use", "deleting"):
            with self.subTest(state=state):
                directory.mkdir(exist_ok=True)
                (self.root / "describe-volumes.called").unlink(missing_ok=True)
                self.responses["describe-volumes"] = {"first": [], "then": [["vol-remaining", state, []]]}
                deleting = state == "deleting"
                output = self.run_playbook(
                    "playbooks/down.yml", succeeds=deleting, bench_session_dir=str(directory),
                    **({} if deleting else {"leftovers_retries": 0}),
                )
                self.assertEqual(directory.exists(), not deleting)
                if deleting:
                    self.assertIn("Session cleanup complete.", output)
                    self.assertIn("EBS volumes AWS is deleting · vol-remaining", output)
                    self.assertNotIn("retrying", output)
                else:
                    self.assertIn("Volumes tagged Project=mahdibm-materials: vol-remaining", output)
                    self.assertNotIn("Session cleanup complete.", output)

    def test_bootstrap_reports_the_correct_login_for_expired_credentials(self):
        for error, command in (("ExpiredToken", "login"), ("SSO session expired", "sso login")):
            with self.subTest(error=error):
                self.responses["get-caller-identity"] = {"error": error}
                output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="bootstrap")
                self.assertIn(f"make aws ARGS='{command}'", output)

    def test_builder_marks_login_expiry_warnings(self):
        playbook = self.root / "login-expiry.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.include_tasks: {ANSIBLE}/tasks/check-login-expiry.yml\n"
        )
        marker = PROGRESS_MARKER.decode()
        for sessions, warning in (({"error": "AccessDenied\nRaw response"}, "without verifying"),
                                  ([0, 32503680000], "expire in less than 30 minutes")):
            with self.subTest(warning=warning), patch.dict(os.environ, BENCH_BUILDER_PROGRESS=marker):
                self.responses["list-sessions"] = sessions
                output = self.run_playbook(playbook, succeeds=True, bench_builder=True)
                notices = [json.loads(line[len(marker):]) for line in output.splitlines() if line.startswith(marker)]
                self.assertEqual(len(notices), 1, output)
                self.assertIn(warning, notices[0])
                self.assertNotIn("Raw response", output)

    def test_bootstrap_requires_a_default_vpc(self):
        self.responses["describe-vpcs"] = []
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="bootstrap")
        self.assertIn("make aws ARGS='ec2 create-default-vpc'", output)

    def test_bootstrap_allows_a_missing_or_project_owned_topic(self):
        self.responses["describe-vpcs"] = ["vpc-default"]
        self.expected_arguments["list-tags-for-resource"] = [
            "arn:aws:sns:us-east-2:123456789012:mahdibm-materials-alerts", "us-east-2", "mahdibm-materials",
        ]
        tags = [
            {"Key": "Project", "Value": "mahdibm-materials"},
            {"Key": "ManagedBy", "Value": "terraform"},
            {"Key": "mahdibm-materials-costs", "Value": "bootstrap"},
        ]
        for topic in (
            {"error": "An error occurred (ResourceNotFound) when calling the ListTagsForResource operation"},
            {"Tags": tags},
            {"Tags": [*tags, {"Key": "mahdibm-materials-session-costs", "Value": "bootstrap"}]},
        ):
            with self.subTest(topic=topic):
                self.responses["list-tags-for-resource"] = topic
                context = self.root / "context.json"
                self.run_playbook(
                    "playbooks/check-bootstrap.yml", succeeds=True, bootstrap_action="bootstrap",
                    bench_context_file=str(context),
                )
                self.assertEqual(json.loads(context.read_text()), {
                    "account": "123456789012", "region": "us-east-2", "profile": "mahdibm-materials",
                })

    def test_bootstrap_rejects_an_unreadable_or_foreign_topic(self):
        self.responses["describe-vpcs"] = ["vpc-default"]
        for topic, message in (
            (
                {"error": "An error occurred (AccessDenied) when calling the ListTagsForResource operation"},
                "Check sns:ListTagsForResource access, then retry `make bootstrap`.",
            ),
            ({"Tags": [{"Key": "Project", "Value": "someone-else"}]}, "Check the topic's ownership"),
        ):
            with self.subTest(topic=topic):
                self.responses["list-tags-for-resource"] = topic
                output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="bootstrap")
                self.assertIn(message, output)

    def test_unbootstrap_protects_a_session_even_without_local_files(self):
        self.responses.update({
            "describe-instances": [], "describe-volumes": [], "list-schedules": [["terminate", "ENABLED"]], "list-schedule-groups": [],
        })
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="unbootstrap")
        self.assertIn("make down", output)
        self.responses["list-schedules"] = []
        self.responses["list-schedule-groups"] = [["mahdibm-materials-session-ci", "ACTIVE"]]
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="unbootstrap")
        self.assertIn("mahdibm-materials-session-ci", output)
        self.responses["list-schedule-groups"] = []
        alarm = "arn:aws:cloudwatch:us-east-2:123456789012:alarm:mahdibm-materials-schedule-errors-ci"
        self.responses["get-resources"] = [[alarm, None, [{"Key": "mahdibm-materials-session-costs", "Value": "ci"}]]]
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="unbootstrap")
        self.assertIn(alarm, output)
        self.responses["get-resources"] = []
        self.run_playbook("playbooks/check-bootstrap.yml", succeeds=True, bootstrap_action="unbootstrap")

    def test_bulk_preflight_requires_a_local_session_for_the_project_resources(self):
        self.responses.update({
            "describe-instances": [
                ["i-test", "running", [{"Key": "mahdibm-materials-session-costs", "Value": "ci"}]],
                ["i-prefixed", "running", [{"Key": "mahdibm-materials-session-costs", "Value": "session-ci"}]],
            ],
            "describe-volumes": [], "list-schedules": [], "list-schedule-groups": [["mahdibm-materials-session-ci", "ACTIVE"]],
        })
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="check-sessions", bench_known_session_names=[])
        self.assertIn("i-test", output)
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="check-sessions", bench_known_session_names=["ci"])
        self.assertIn("i-prefixed", output)
        self.run_playbook("playbooks/check-bootstrap.yml", succeeds=True, bootstrap_action="check-sessions", bench_known_session_names=["ci", "session-ci"])

    def test_named_down_only_reads_the_selected_session_and_tolerates_a_missing_group(self):
        self.responses.update({
            "describe-instances": [], "describe-volumes": [], "list-schedules": {"error": "(ResourceNotFoundException)"},
            "list-schedule-groups": [["mahdibm-materials-session-ci-long", "ACTIVE"]],
        })
        self.expected_arguments.update({
            "describe-instances": ["Name=tag:mahdibm-materials-session-costs,Values=ci"],
            "describe-volumes": ["Name=tag:mahdibm-materials-session-costs,Values=ci"],
            "list-schedules": ["mahdibm-materials-session-ci"],
            "list-schedule-groups": ["mahdibm-materials-session-ci"],
            "get-resources": ["Key=mahdibm-materials-session-costs,Values=ci", "Key=Project,Values=mahdibm-materials"],
        })
        path = self.root / "session"
        path.mkdir()
        output = self.run_playbook("playbooks/down.yml", succeeds=True, session="ci", bench_session_dir=str(path), bench_preflight_only=True)
        self.assertNotIn("── CLEANUP SUMMARY", output)
        self.assertNotIn("Session cleanup complete.", output)
        self.assertTrue(path.is_dir())
        self.run_playbook("playbooks/down.yml", succeeds=True, session="ci", bench_session_dir=str(path))
        self.assertFalse(path.exists())

    def recorded_instance(self, name="ci", saved_tags=None):
        terraform = self.root / "terraform"
        state = {"resources": [{
            "mode": "managed", "type": "aws_instance", "name": "bench",
            "instances": [{"attributes": {"id": "i-test", "arn": "arn:aws:ec2:us-east-2:123456789012:instance/i-test"}}],
        }]}
        state["resources"][0]["instances"][0]["attributes"]["tags"] = saved_tags or {}
        terraform.write_text(f"#!/usr/bin/env bash\n[ \"$2\" = state ] && [ \"$3\" = pull ] || exit 1\nprintf '%s\\n' '{json.dumps(state)}'\n")
        terraform.chmod(0o700)
        tags = [
            {"Key": "Project", "Value": "mahdibm-materials"},
            {"Key": "mahdibm-materials-session-costs", "Value": name},
        ]
        self.responses.update({
            "describe-instances": {"scoped": [], "by-id": [{"InstanceId": "i-test", "Tags": tags, "State": {"Name": "running"}}]},
            "describe-volumes": [], "list-schedules": [], "list-schedule-groups": [],
        })
        selected = {
            "session": name, "bench_session_exists": True, "bench_preflight_only": True,
            "bench_session_outputs": {"account_id": "123456789012", "region": "us-east-2", "session_name": name},
            "bench_session_dir": str(self.root / "session"),
        }
        return selected, tags

    def test_an_unexpected_builder_is_never_treated_as_a_benchmark_for_cleanup(self):
        selected, tags = self.recorded_instance()
        tags.append({"Key": "mahdibm-materials-purpose", "Value": "builder"})
        output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
        self.assertIn("AWS ownership does not match this session", output)

    def test_builder_cleanup_requires_the_live_attempt_and_purpose(self):
        saved = {"mahdibm-materials-purpose": "builder", "mahdibm-materials-build-id": "abc123def456"}
        for name in ("ami-arm-abc123def456", "ami-builder-arm-abc123def456"):
            with self.subTest(name=name):
                selected, tags = self.recorded_instance(name, saved)
                tags.extend({"Key": key, "Value": value} for key, value in saved.items())
                self.run_playbook("playbooks/down.yml", succeeds=True, **selected)
                tags[-1]["Value"] = "different"
                output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
                self.assertIn("AWS ownership does not match this session for i-test", output)

        selected, _ = self.recorded_instance("ami-builder-arm-012345abcdef", saved)
        output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
        self.assertIn("The saved builder ID does not match its workspace.", output)

    def test_builder_does_not_announce_skipped_checkout_sync(self):
        up = ANSIBLE / "playbooks/up.yml"
        sync = next(entry for entry in yaml.safe_load(up.read_text()) if entry.get("ansible.builtin.import_playbook") == "sync.yml")
        sync["ansible.builtin.import_playbook"] = str(up.parent / "sync.yml")
        playbook = self.root / "builder.yml"
        playbook.write_text(json.dumps([
            {
                "hosts": "localhost", "connection": "local", "gather_facts": False,
                "tasks": [{
                    "name": "Add the local builder test host",
                    "ansible.builtin.add_host": {"name": "builder-test", "groups": ["benchmark"], "ansible_connection": "local"},
                }],
            },
            sync,
        ]))
        output = self.run_playbook(
            playbook, succeeds=True, bench_builder=True, bench_repository_dir=str(self.root),
            bench_session_dir=str(self.root), sync_directory=str(self.root / "checkout"),
            sync_record_path=str(self.root / "checkout.snapshot"),
        )
        self.assertIn("Add the local builder test host", output)
        self.assertNotIn("CHECKOUT SYNC", output)
        self.assertNotIn("Syncing the checkout", output)
        self.assertFalse((self.root / "checkout").exists())

    def test_builder_reports_success_after_cleaning_temporary_files(self):
        _, cleanup, marker = yaml.safe_load((ANSIBLE / "roles/prepare_machine/tasks/sanitize.yml").read_text())
        temporary = self.root / "tmp"
        runtime = self.root / "run"
        temporary.mkdir()
        runtime.mkdir()
        environment = cleanup["environment"]
        environment["TMPDIR"] = str({"/tmp": temporary, "/run": runtime}[environment.get("TMPDIR", "/tmp")])
        cleanup["ansible.builtin.shell"] = {
            "cmd": "mv tmp cleaned",
            "chdir": str(self.root),
            "executable": "/bin/bash",
        }
        playbook = self.root / "sanitize.yml"
        playbook.write_text(json.dumps([{
            "hosts": "localhost", "connection": "local", "gather_facts": False, "tasks": [cleanup, marker],
        }]))
        self.run_playbook(
            playbook, succeeds=True, ansible_become=False, bench_builder=True, bench_region="us-east-2",
            bench_session_dir=str(self.root), prepare_machine_benchmark_user="ubuntu",
            bench_build={"image": {"build_id": "test-build"}},
            bench_session_outputs={"account_id": "123456789012", "instance_id": "i-test", "image": {"id": "ami-source"}},
        )
        self.assertTrue((self.root / "cleaned").is_dir())
        self.assertEqual(json.loads((self.root / "image-ready.json").read_text()),
                         {"instance_id": "i-test", "build_id": "test-build"})

    def test_builder_announces_reboot_only_when_required(self):
        role = ANSIBLE / "roles/prepare_machine/tasks"
        _, package_check, restart = yaml.safe_load((role / "reboot.yml").read_text())
        package_check["ansible.builtin.stat"]["path"] = "{{ reboot_flag }}"
        for task in restart["block"]:
            if "ansible.builtin.reboot" in task:
                del task["ansible.builtin.reboot"]
                task["ansible.builtin.debug"] = {"msg": "Would reboot now"}
            else:
                self.assertIn("ansible.builtin.debug", task)
        playbook = self.root / "reboot.yml"
        playbook.write_text(json.dumps([{
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "tasks": [
                {"ansible.builtin.set_fact": {
                    "prepare_machine_missing_kernel_parameters": [],
                }},
                package_check,
                restart,
            ],
        }]))
        flag = self.root / "reboot-required"
        for required in (False, True):
            if required:
                flag.touch()
            with self.subTest(required=required):
                output = self.run_playbook(playbook, succeeds=True, reboot_flag=str(flag))
                self.assertNotIn("Callback dispatch", output)
                self.assertEqual("Rebooting for package updates" in output, required, output)
                self.assertEqual("Would reboot now" in output, required, output)
                if required:
                    self.assertLess(output.index("Rebooting for package updates"), output.index("Would reboot now"))

    def test_up_rejects_mac_instances_before_aws(self):
        self.responses["get-caller-identity"] = {"first": {}, "then": {}}
        output = self.run_playbook(
            "playbooks/up.yml", succeeds=False, session="ci", bench_options={"type": "mac-m4pro.metal", "market": "on-demand"},
        )
        self.assertIn("EC2 Mac instances are unsupported", output)
        self.assertIn("Dedicated Host for at least 24 hours", output)
        self.assertFalse((self.root / "get-caller-identity.called").exists(), output)

    def test_resume_requires_a_recorded_benchmark_ami_before_aws(self):
        self.responses["get-caller-identity"] = {"first": {}, "then": {}}
        for outputs in ({}, {"image": {"mode": "stock"}}):
            with self.subTest(outputs=outputs):
                output = self.run_playbook(
                    "playbooks/up.yml", succeeds=False, session="ci", bench_session_exists=True,
                    bench_options={}, bench_session_outputs=outputs,
                )
                self.assertIn("This session has no recorded benchmark AMI", output)
                self.assertFalse((self.root / "get-caller-identity.called").exists(), output)

    def test_resume_compares_the_rounded_duration_in_minutes(self):
        self.responses["describe-instances"] = ["running", None, None]
        session = {
            "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2a",
            "instance_id": "i-bench", "instance_type": "c9gd.medium", "public_ip": "192.0.2.1",
            "minutes": 20, "market": "on-demand", "hourly_price_usd": "0.0534", "image": {"mode": "ami"},
            "deadline_unix": 1893459600, "deadline_calendar": "2030-01-01 01:00:00 UTC",
        }
        for hours, message in (
            ("0.32999", "--hours must be between 20 minutes and 30 hours"),
            ("0.33", "Cannot resume without"),
            ("0.34", "20 min, deadline"),
        ):
            with self.subTest(hours=hours):
                output = self.run_playbook(
                    "playbooks/up.yml", session="ci", succeeds=False, bench_options={"hours": hours},
                    bench_session_exists=True, bench_session_outputs=session, bench_session_dir=str(self.root), bench_seconds_left=600,
                )
                self.assertIn(message, output)

    def test_down_waits_for_termination_before_destroying_the_schedule(self):
        selected, _ = self.recorded_instance()
        self.run_playbook("playbooks/down.yml", succeeds=True, **selected)
        selected.update(bench_preflight_only=False, terminate_retries=1, terminate_delay=0)
        self.responses["terminate-instances"] = {}
        arguments = ["--instance-ids", "i-test", "--region", "us-east-2", "--profile", "mahdibm-materials"]
        self.expected_arguments["terminate-instances"] = ["--skip-os-shutdown", *arguments]
        self.expected_arguments["termination"] = [*arguments, "Reservations[].Instances[].[InstanceId,State.Name]", "--output", "json"]
        self.responses["termination"] = {"first": [["i-test", "shutting-down"]], "then": [["i-test", "terminated"]]}
        output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
        self.assertIn("ci · shutting-down · next check 2/2", output)
        self.assertLess(output.index("Wait for EC2 to confirm termination"), output.index("Terraform failed to destroy"))
        self.responses["describe-instances"]["by-id"][0]["State"]["Name"] = "terminated"
        output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
        self.assertNotIn("Request termination", output)
        self.assertIn("Terraform failed to destroy", output)

    def test_down_keeps_the_schedule_until_ec2_confirms_the_recorded_instance_terminated(self):
        selected, _ = self.recorded_instance()
        selected.update(bench_preflight_only=False, terminate_retries=1, terminate_delay=0)
        self.responses["terminate-instances"] = {}
        for response in ({"error": "AccessDenied"}, [], [["i-test", "shutting-down"]], [["i-other", "terminated"]]):
            with self.subTest(response=response):
                self.responses["termination"] = response
                output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
                self.assertIn("Cleanup stopped before removing the schedules", output)
                self.assertNotIn("Terraform failed to destroy", output)
                if isinstance(response, dict):
                    self.assertIn("AccessDenied", output)
                    self.assertNotIn("next check", output)

    def test_down_compares_the_recorded_instance_id_with_its_live_tags(self):
        selected, tags = self.recorded_instance()
        tags[1]["Value"] = "session-ci"
        output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
        self.assertIn("AWS ownership does not match this session for i-test", output)
        tags[1]["Value"] = "ci"
        self.responses["describe-instances"]["by-id"][0]["BlockDeviceMappings"] = [
            {"Ebs": {"VolumeId": "vol-foreign", "DeleteOnTermination": True}},
        ]
        output = self.run_playbook("playbooks/down.yml", succeeds=False, **selected)
        self.assertIn("AWS ownership does not match this session for i-test", output)

    def test_unbootstrap_requires_the_account_and_region_in_its_saved_state(self):
        bootstrap = self.root / "bootstrap"
        bootstrap.mkdir()
        state = {"resources": [
            {"mode": "data", "type": "aws_caller_identity", "name": "current", "instances": [{"attributes": {"account_id": "123456789012"}}]},
            {"mode": "data", "type": "aws_region", "name": "current", "instances": [{"attributes": {"region": "us-west-2"}}]},
            {"mode": "managed", "type": "aws_sns_topic", "name": "alerts", "instances": [{"attributes": {}}]},
        ]}
        (bootstrap / "terraform.tfstate").write_text(json.dumps(state))
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="unbootstrap")
        self.assertIn("in us-west-2", output)

    def test_new_session_rejects_existing_alerts_even_with_no_tags(self):
        playbook = self.root / "name.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/check-session-name.yml\n"
        )
        self.responses.update({
            "describe-instances": [], "describe-volumes": [], "list-schedules": [], "list-schedule-groups": [],
            "describe-alarms": [], "describe-rule": {"error": "(ResourceNotFoundException)"},
        })
        self.expected_arguments.update({
            "describe-alarms": ["mahdibm-materials-schedule-errors-test"],
            "describe-rule": ["mahdibm-materials-spot-session-test"],
        })
        variables = {"session": "test", "bench_region": "us-east-2"}
        self.run_playbook(playbook, succeeds=True, up_market="spot", **variables)
        self.responses["describe-rule"] = "mahdibm-materials-spot-session-test"
        output = self.run_playbook(playbook, succeeds=False, up_market="spot", **variables)
        self.assertIn("choose a different `--name`", output)
        self.responses["describe-alarms"] = ["mahdibm-materials-schedule-errors-test"]
        output = self.run_playbook(playbook, succeeds=False, up_market="on-demand", **variables)
        self.assertIn("choose a different `--name`", output)
        self.responses.update({"describe-alarms": [], "describe-rule": {"error": "AccessDenied"}})
        output = self.run_playbook(playbook, succeeds=False, up_market="spot", **variables)
        self.assertIn("AWS events describe-rule failed.", output)
        self.assertIn("AccessDenied", output)
        self.run_playbook(playbook, succeeds=True, up_market="on-demand", **variables)
        self.responses["list-schedules"] = {"error": "AccessDenied"}
        output = self.run_playbook(playbook, succeeds=False, up_market="spot", **variables)
        self.assertIn("AWS scheduler list-schedules failed.", output)
        self.assertNotIn("AWS events describe-rule", output)

    def test_new_launch_checks_all_machine_reads_before_image_selection(self):
        email = "alerts@example.org"
        policy_id, policy = self.bootstrap_alerts("123456789012", "us-east-2", email)
        (self.root / "config.py").symlink_to(ANSIBLE / "config.py")
        (self.root / "ami.py").write_text("raise SystemExit('Reached image selection')\n")
        self.responses.update({
            "get-topic-attributes": {"Attributes": {"Policy": json.dumps({**policy, "Id": policy_id})}},
            "list-subscriptions-by-topic": [email],
            "describe-instances": [], "describe-volumes": [], "list-schedules": [], "list-schedule-groups": [],
            "describe-alarms": [], "describe-rule": {"error": "(ResourceNotFoundException)"},
            "describe-vpcs": ["vpc-id"], "list-sessions": [4102444800],
            "describe-instance-types": [{"type": "c7g.large", "architectures": ["arm64"], "burstable": False, "vcpus": 2}],
            "describe-instance-type-offerings": ["c7g.large/us-east-2c"],
            "describe-subnets": ["us-east-2c"], "get-service-quota": "8.0",
            "get-products on-demand": price_list(("USE2-BoxUsage:c7g.large", "Hrs", "0.0723")),
            "get-role": "role", "describe-spot-price-history": [{"type": "c7g.large", "zone": "us-east-2c", "price": "0.0305"}],
        })
        self.expected_arguments.update({
            "describe-instance-type-offerings": ["us-east-2", "Name=instance-type,Values=c7g.large"],
            "get-service-quota": ["us-east-2", "L-34B43A08"],
            "get-products on-demand": ["us-east-1", "us-east-2", "c7g.large", "Linux", "OnDemand"],
            "describe-spot-price-history": ["--instance-types", "c7g.large", "--start-time", "us-east-2"],
        })

        def launch():
            return self.run_playbook(
                "playbooks/up.yml", succeeds=False, session="test", bench_session_dir=str(self.root),
                bench_ansible_dir=str(self.root), bench_options={"type": "c7g.large", "ssh_ip": "192.0.2.1/32"},
            )

        output = launch()
        self.assertIn("Reached image selection", output)
        self.assertNotIn("WARNING: Could not read", output)
        self.assertNotIn("Reserve the session directory", output)
        self.responses["get-service-quota"] = "1"
        output = launch()
        self.assertIn("c7g.large needs 2 vCPUs", output)
        self.assertNotIn("Reached image selection", output)
        self.responses["get-service-quota"] = {"error": "AccessDenied"}
        self.responses["get-products on-demand"] = {"error": "No price access"}
        output = launch()
        self.assertIn("No price access", output)
        self.assertNotIn("Reached image selection", output)

    def test_unconfirmed_termination_blocks_setup_but_allows_status(self):
        playbook = self.root / "schedule.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/check-termination-schedule.yml\n"
        )
        self.responses["get-schedule"] = {"error": "ResourceNotFoundException"}
        output = self.run_playbook(playbook, succeeds=False, bench_region="us-east-2")
        self.assertIn("AWS termination is unconfirmed", output)
        self.run_playbook(playbook, succeeds=True, bench_region="us-east-2", schedule_required=False)

    def bootstrap_alerts(self, account, region, email):
        topic = f"arn:aws:sns:{region}:{account}:mahdibm-materials-alerts"
        rule = f"arn:aws:events:{region}:{account}:rule/mahdibm-materials-spot-interruptions"
        alarm = f"arn:aws:cloudwatch:{region}:{account}:alarm:mahdibm-materials-schedule-errors"
        policy = {"Statement": [{
            "Sid": "SpotInterruptions", "Effect": "Allow", "Action": "SNS:Publish",
            "Principal": {"Service": "events.amazonaws.com"}, "Resource": topic,
            "Condition": {"ArnLike": {"aws:SourceArn": [rule, rule.replace("interruptions", "session-*")]}},
        }, {
            "Sid": "CloudWatchAlarms", "Effect": "Allow", "Action": "SNS:Publish",
            "Principal": {"Service": "cloudwatch.amazonaws.com"}, "Resource": topic,
            "Condition": {"ArnLike": {"aws:SourceArn": [alarm, alarm + "-*"]}, "StringEquals": {"aws:SourceAccount": account}},
        }]}
        (self.root / "bootstrap").mkdir()
        policy_id = json.loads((ANSIBLE.parent / "config.json").read_text())["bootstrap"]["policy_id"]
        (self.root / "config.json").write_bytes((ANSIBLE.parent / "config.json").read_bytes())
        (self.root / "config.local.json").write_text(json.dumps({"bootstrap": {"alerts_email": email}}))
        return policy_id, policy

    def test_new_launch_requires_the_current_policy_and_configured_email(self):
        policy_id, policy = self.bootstrap_alerts("123456789012", "us-east-2", "alerts@example.org")
        self.responses["list-subscriptions-by-topic"] = ["other@example.org"]
        playbook = self.root / "confirm.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/ensure-bootstrapped.yml\n"
        )
        account = dict(bench_account_id="123456789012", bench_region="us-east-2")
        self.responses["get-topic-attributes"] = {"error": "(NotFound)"}
        output = self.run_playbook(playbook, succeeds=False, **account)
        self.assertEqual(output.count("Run `make bootstrap`"), 1, output)
        self.responses["get-topic-attributes"] = {"Attributes": {"Policy": json.dumps(policy), "SubscriptionsConfirmed": "1"}}
        output = self.run_playbook(playbook, succeeds=False, **account)
        self.assertIn("Run `make bootstrap`", output)
        policy["Id"] = policy_id
        self.responses["get-topic-attributes"]["Attributes"]["Policy"] = json.dumps(policy)
        output = self.run_playbook(playbook, succeeds=False, **account)
        self.assertIn("Confirm subscription", output)
        self.assertNotIn("other@example.org", output)
        self.responses["list-subscriptions-by-topic"].append("alerts@example.org")
        self.run_playbook(playbook, succeeds=True, **account)
        self.responses["list-subscriptions-by-topic"] = {"error": "AccessDenied"}
        output = self.run_playbook(playbook, succeeds=False, **account)
        self.assertIn("Check sns:ListSubscriptionsByTopic access", output)
        self.assertIn("retry `make up", output)
        self.assertNotIn("Confirm subscription", output)

    def run_launch(
        self, *, apply_error=CAPACITY_ERROR, later_error=None, plan_error="", succeeds=False,
        leftovers=None, market="spot", **variables,
    ):
        calls = self.root / "launch-calls"
        calls.write_text("")
        terraform = self.root / "terraform"
        terraform.write_text("""#!/usr/bin/env bash
case "$1 $2" in
    'version -json') echo '{"terraform_version":"1.17.2"}' ;;
    'providers schema'|'show -json') echo '{"format_version":"1.0"}' ;;
    'workspace show') echo "$TF_WORKSPACE" ;;
    'workspace list') echo "* $TF_WORKSPACE" ;;
    'plan '*)
        echo plan >> launch-calls
        [[ "$TF_CLI_ARGS_plan" == "-parallelism=2 -replace=time_offset.deadline" ]] || exit 1
        if [[ -n "$TEST_LAUNCH_PLAN_ERROR" ]]; then
            printf 'Unrelated Terraform stdout\\n%s\\n' "$TEST_LAUNCH_CAPACITY_ERROR"
            printf '%s\\n' "$TEST_LAUNCH_PLAN_ERROR" >&2
            exit 1
        fi
        [[ " $* " == *" -var launch_max_retries=3 "* ]] && exit 2
        echo 'Missing launch retry limit' >&2
        exit 1 ;;
    'validate ') ;;
    'output -no-color') echo '{}' ;;
    'apply '*)
        echo apply >> launch-calls
        error="$TEST_LAUNCH_APPLY_ERROR"
        if [ "$(grep -c '^apply$' launch-calls)" -gt 1 ]; then
            error="$TEST_LAUNCH_LATER_ERROR"
        fi
        [[ -z "$error" ]] && exit 0
        echo 'Unrelated Terraform stdout'
        printf '%s\\n' "$error" >&2
        exit 1 ;;
    *) exit 1 ;;
esac
""")
        terraform.chmod(0o700)
        playbook = self.root / "launch.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            "    - ansible.builtin.set_fact:\n        up_availability_zone: us-east-2a\n"
            f"    - ansible.builtin.include_tasks: {ANSIBLE}/tasks/launch-machine.yml\n"
        )
        directory = self.root / "session"
        directory.mkdir(exist_ok=True)
        (directory / "terraform.tfvars.json").write_text("{}")
        arguments = f"-n ci -t c9gd.medium -H 2 -m {market} --zone=us-east-2a -- -vv"
        self.responses.update({
            "describe-instances": [], "list-schedules": [], "list-schedule-groups": [],
            "describe-volumes": {"first": [], "then": leftovers} if leftovers else [],
        })
        variables.setdefault("up_other_offers", [{"zone": "us-east-2c", "price": "0.05"}])
        with patch.dict(
            os.environ, BENCH_MAKE_TARGET="up", BENCH_MAKE_ARGS=json.dumps(arguments.split()),
            TF_CLI_ARGS_plan="-parallelism=2",
            BENCH_MAKE_OVERRIDES="", ARGS="", TEST_LAUNCH_PLAN_ERROR=plan_error, TEST_LAUNCH_APPLY_ERROR=apply_error,
            TEST_LAUNCH_LATER_ERROR=apply_error if later_error is None else later_error,
            TEST_LAUNCH_CAPACITY_ERROR=CAPACITY_ERROR,
        ):
            output = self.run_playbook(
                playbook, succeeds=succeeds, session="ci", bench_session_dir=str(directory),
                up_instance_type="c9gd.medium", up_market=market, up_hourly_price_usd="0.25",
                up_capacity_delay=0, **variables,
            )
        return output, calls.read_text().splitlines()

    def test_failed_launch_reports_capacity_before_cleanup_and_suggests_retry_after_verification(self):
        for leftovers in ([], [["vol-left", "available", []]]):
            with self.subTest(leftovers=leftovers):
                output, calls = self.run_launch(leftovers=leftovers)
                self.assertEqual(calls.count("apply"), 2, output)
                self.assertEqual(output.count("Will retry in"), 1, output)
                self.assertIn(
                    "InsufficientInstanceCapacity · EC2 has no capacity for c9gd.medium in us-east-2a · "
                    "Will retry in 0s (attempt 2, 4 min limit)",
                    output,
                )
                self.assertNotIn("192.0.2.1", output)
                self.assertNotIn("Unrelated Terraform stdout", output)
                self.assertNotIn("Waiting for EC2 to confirm termination", output)
                cleanup = output.index("Using the AWS profile")
                self.assertLess(output.index("Server.InsufficientInstanceCapacity: test <IP>"), cleanup)
                self.assertLess(output.index("Reached the limit of 2 launch attempts."), cleanup)
                self.assertLess(output.index("Terraform allows up to 3 attempts per EC2 request."), cleanup)
                self.assertEqual((self.root / "session").exists(), bool(leftovers))
                if leftovers:
                    self.assertIn("Could not verify cleanup", output)
                    self.assertNotIn("make up ARGS=", output)
                else:
                    verified = output.index("Verified that no session resources remain")
                    retry = output.index("Retry the same command you were running.")
                    zone = output.index("Try us-east-2c at $0.0500/h")
                    instance_type = output.index("make list-machines")
                    self.assertLess(cleanup, verified)
                    self.assertLess(verified, retry)
                    self.assertLess(retry, zone)
                    self.assertLess(zone, instance_type)
                    self.assertLess(instance_type, output.index("--market on-demand"))
                    self.assertIn("make up ARGS='-n ci -t c9gd.medium -H 2 -m spot --zone=us-east-2c -- -vv'", output)
                    self.assertIn("make up ARGS='-n ci -t c9gd.medium -H 2 -m on-demand --zone=us-east-2a -- -vv'", output)
                    self.assertRegex(output, r"On-Demand[^\n]*\$0\.2500/h")

    def test_failed_on_demand_launch_suggests_retry_and_other_types(self):
        output, _ = self.run_launch(market="on-demand", up_capacity_deadline=0, up_other_offers=[])
        self.assertLess(output.index("Retry the same command you were running."), output.index("make list-machines"))
        self.assertNotIn("make up ARGS=", output)
        self.assertNotIn("--market on-demand", output)
        self.assertNotIn("Try us-east-2c", output)

    def test_launch_can_recover_on_the_next_attempt(self):
        output, calls = self.run_launch(later_error="", succeeds=True)
        self.assertEqual(calls.count("apply"), 2, output)
        self.assertIn("Will retry in 0s (attempt 2, 4 min limit)", output)
        self.assertIn("You're now being billed for it.", output)
        self.assertNotIn("Cleaning up the failed launch", output)
        self.assertTrue((self.root / "session").exists())

    def test_builder_launch_marks_capacity_and_billing_notices(self):
        marker = PROGRESS_MARKER.decode()
        with patch.dict(os.environ, BENCH_BUILDER_PROGRESS=marker):
            output, calls = self.run_launch(later_error="", succeeds=True, bench_builder=True)
        notices = [json.loads(line[len(marker):]) for line in output.splitlines() if line.startswith(marker)]
        self.assertEqual(calls.count("apply"), 2, output)
        self.assertEqual(len(notices), 2, output)
        self.assertIn("Will retry in 0s (attempt 2, 4 min limit)", notices[0])
        self.assertIn("You're now being billed for it.", notices[1])

    def test_builder_launch_reports_quota_before_retry_advice(self):
        quota_error = "Error: creating EC2 Instance: operation error EC2: RunInstances, api error VcpuLimitExceeded: quota exceeded"
        with patch.dict(os.environ, BENCH_BUILDER_PROGRESS=PROGRESS_MARKER.decode()):
            output, calls = self.run_launch(market="on-demand", apply_error=quota_error,
                                            bench_builder=True, up_standard_instance=True, up_vcpus=2)
        self.assertEqual(calls.count("apply"), 1, output)
        self.assertLess(output.index("VcpuLimitExceeded"), output.index("make check-quota"))
        self.assertLess(output.index("make check-quota"), output.index("You can retry the build with `make bootstrap`."))
        self.assertNotIn("Unrelated Terraform stdout", output)

    def test_launch_reports_when_the_deadline_stops_capacity_retries(self):
        output, calls = self.run_launch(up_capacity_deadline=0)
        self.assertEqual(calls.count("apply"), 1, output)
        self.assertIn("Server.InsufficientInstanceCapacity", output)
        self.assertNotIn("Will retry in", output)
        self.assertIn("Launch attempt 1 failed. No time to retry within the 4 min limit.", output)
        self.assertNotIn("Reached the limit of 2 launch attempts.", output)
        self.assertLess(output.index("Terraform allows up to 3 attempts per EC2 request."), output.index("exceeded maximum number of attempts, 3"))
        self.assertIn("Verified that no session resources remain", output)

    def test_launch_does_not_retry_other_errors(self):
        error = "Error: UnauthorizedOperation"
        output, calls = self.run_launch(apply_error=error)
        self.assertEqual(calls.count("apply"), 1, output)
        self.assertIn(error, output)
        self.assertNotIn("Will retry in", output)
        self.assertIn("Verified that no session resources remain", output)

    def test_launch_plan_failure_reports_stderr_without_retrying(self):
        error = "Error: invalid Terraform configuration"
        output, calls = self.run_launch(plan_error=error)
        self.assertEqual(calls, ["plan"], output)
        self.assertIn(error, output)
        self.assertNotIn("Unrelated Terraform stdout", output)
        self.assertNotIn("InsufficientInstanceCapacity", output)
        self.assertNotIn("COMMAND:", output)
        self.assertNotIn("Try us-east-2c", output)
        self.assertNotIn("make up ARGS=", output)

    def test_launch_with_mixed_errors_does_not_retry(self):
        error = "Error: AccessDenied reading its subnet"
        output, calls = self.run_launch(apply_error=f"{CAPACITY_ERROR}\n\n{error}")
        self.assertEqual(calls.count("apply"), 1, output)
        self.assertIn("Server.InsufficientInstanceCapacity", output)
        self.assertIn(error, output)
        self.assertNotIn("Terraform allows up to 3 attempts per EC2 request.", output)
        self.assertNotIn("Try us-east-2c", output)
        self.assertNotIn("make up ARGS=", output)

    def test_launch_stops_when_a_retry_fails_with_a_different_error(self):
        output, calls = self.run_launch(later_error="Error: UnauthorizedOperation")
        self.assertEqual(calls.count("apply"), 2, output)
        self.assertIn("Will retry in 0s (attempt 2, 4 min limit)", output)
        self.assertIn("Error: UnauthorizedOperation", output)
        self.assertNotIn("Terraform allows up to 3 attempts per EC2 request.", output)
        self.assertNotIn("make up ARGS=", output)

    def test_quota_suggestions_start_at_96_then_192_then_double(self):
        self.responses.update({
            "list-requested-service-quota-change-history-by-quota": {"RequestedQuotas": []},
            "get-role": "role",
        })
        for limit, expected in [(48, 96), (96, 192), (128, 192), (192, 384), (384, 768), (448, 896)]:
            with self.subTest(limit=limit):
                self.responses["get-service-quota"] = str(limit)
                output = self.run_playbook("playbooks/check-quota.yml", succeeds=True)
                self.assertEqual(output.count(f"To request {expected} vCPUs, run\n"), 2, output)
                self.assertEqual(output.count(f"--desired-value {expected} "), 2, output)

    def test_quota_suggestions_require_a_manual_check_when_history_is_unavailable(self):
        self.responses.update({
            "get-service-quota": "5",
            "get-role": "role",
            "list-requested-service-quota-change-history-by-quota": {"error": "AccessDenied"},
        })
        output = self.run_playbook("playbooks/check-quota.yml", succeeds=True)
        warning = "To request 96 vCPUs, run this command only if AWS Service Quotas shows no pending request."
        self.assertEqual(output.count(warning), 2, output)

    def test_quota_suggestions_use_open_requests_for_each_market(self):
        self.responses.update({
            "describe-instances": [
                {"state": "running", "type": "c8g.large", "market": "spot", "cores": 2, "threads": 1},
                {"state": "pending", "type": "x2idn.32xlarge", "market": "spot", "cores": 64, "threads": 2},
                {"state": "running", "type": "u7i-6tb.112xlarge", "market": None, "cores": 224, "threads": 2},
            ],
            "get-service-quota": "0",
            "get-role": "role",
            "list-requested-service-quota-change-history-by-quota": {
                "L-34B43A08": {"RequestedQuotas": [
                    {"Status": "CASE_OPENED", "DesiredValue": 96.0, "Created": "2026-12-13T16:00:00Z"},
                    {"Status": "DENIED", "DesiredValue": 768, "Created": "2026-12-12T16:00:00Z"},
                ]},
                "L-1216C47A": {"RequestedQuotas": [
                    {"Status": "PENDING", "DesiredValue": 192, "Created": "2026-12-13T16:00:00Z"},
                ]},
            },
        })
        output = self.run_playbook("playbooks/check-quota.yml", succeeds=True)
        self.assertIn("These quotas don't cover the few non-Standard groups such as X and U.", output)
        self.assertIn("Spot Instances: 0 vCPUs", output)
        self.assertIn("On-Demand Instances: 0 vCPUs", output)
        self.assertIn("This project uses 2 vCPUs", output)
        self.assertIn("This project uses 0 vCPUs", output)
        self.assertIn("Standard Spot Instance quota is zero", output)
        self.assertRegex(output, r"request for 96 vCPUs\.\s+To request 192 vCPUs, run this command after approval\.")
        self.assertRegex(output, r"request for 192 vCPUs\.\s+To request 384 vCPUs, run this command after approval\.")
        self.assertIn("--quota-code L-34B43A08 --desired-value 192 ", output)
        self.assertIn("--quota-code L-1216C47A --desired-value 384 ", output)
        advice = output.index("Skip the On-Demand quota increase if you only plan to use Spot Instances.")
        self.assertLess(output.index("On-Demand Instances\n", output.index("IF THESE LIMITS ARE TOO LOW")), advice)
        self.assertLess(advice, output.index("To request 384 vCPUs"))
        self.assertLess(advice, output.index("--quota-code L-1216C47A"))

    def run_prepare(self, topic, *, succeeds, role="role", billing=None):
        self.responses.update({
            "list-tags-for-resource": topic,
            "list-cost-allocation-tags": billing if billing is not None else {"CostAllocationTags": []},
            "get-service-quota": "5",
            "list-requested-service-quota-change-history-by-quota": {"RequestedQuotas": []},
            "get-role": role,
        })
        return self.run_playbook("playbooks/prepare-for-bootstrap.yml", succeeds=succeeds)

    def test_prepare_before_bootstrap(self):
        output = self.run_prepare(
            {"error": "An error occurred (ResourceNotFound) when calling the ListTagsForResource operation"},
            succeeds=True, role={"error": "NoSuchEntity"},
        )
        self.assertIn("These quotas don't cover the few non-Standard groups such as X and U.", output)
        self.assertIn("To create the SNS topic with both cost allocation tags, run", output)
        self.assertIn(
            "make aws ARGS='sns create-topic --name mahdibm-materials-alerts --tags "
            "Key=Project,Value=mahdibm-materials Key=ManagedBy,Value=terraform "
            "Key=mahdibm-materials-costs,Value=bootstrap Key=mahdibm-materials-session-costs,Value=bootstrap "
            "Key=source,Value=https://github.com/MahdiBM/blog-material --region us-east-2'",
            output,
        )
        self.assertEqual(output.count("--desired-value 96 "), 2, output)
        self.assertIn("We recommend Spot Instances for these benchmarks because they usually cost less.", output)
        self.assertIn("To create AWSServiceRoleForEC2Spot, run this command once.", output)
        self.assertIn("iam create-service-linked-role --aws-service-name spot.amazonaws.com", output)
        self.assertNotRegex(output, r"(?i)\boptional\b|let `make bootstrap`")
        headings = (
            "── CURRENT EC2 vCPU QUOTAS · us-east-2",
            "── SPOT INSTANCE ACCESS",
            "── IF THESE LIMITS ARE TOO LOW",
            "── COST ALLOCATION TAGS",
        )
        displayed = tuple(line for line in output.splitlines() if line.startswith("── "))
        self.assertEqual(displayed, tuple(f"{heading} ".ljust(60, "─") for heading in headings), output)

    def test_prepare_recognizes_the_tagged_topic(self):
        tags = [
            {"Key": "mahdibm-materials-costs", "Value": "bootstrap"},
            {"Key": "mahdibm-materials-session-costs", "Value": "bootstrap"},
            {"Key": "ManagedBy", "Value": "terraform"},
            {"Key": "Project", "Value": "mahdibm-materials"},
        ]
        output = self.run_prepare({"Tags": tags}, succeeds=True)
        self.assertNotIn("sns create-topic", output)
        self.assertNotIn("iam create-service-linked-role", output)
        self.assertIn("Spot Instances are enabled for this setup.", output)
        self.assertIn("Waiting for AWS.", output)
        self.assertIn("run `make prepare-for-bootstrap` again", output)
        output = self.run_prepare(
            {"Tags": [tag for tag in tags if tag["Key"] != "mahdibm-materials-session-costs"]},
            succeeds=True,
            billing={"CostAllocationTags": [{"TagKey": "mahdibm-materials-costs", "Status": "Active"}]},
        )
        self.assertEqual(output.count("── COST ALLOCATION TAGS"), 1, output)
        self.assertIn("mahdibm-materials-costs · Active. No action needed.", output)
        self.assertIn("To add the session cost tag to the existing SNS topic, run", output)
        self.assertIn(
            "make aws ARGS='sns tag-resource --resource-arn arn:aws:sns:us-east-2:123456789012:mahdibm-materials-alerts "
            "--tags Key=mahdibm-materials-session-costs,Value=bootstrap --region us-east-2'",
            output,
        )
        self.assertNotIn("sns create-topic", output)
        self.assertNotRegex(output, r"(?i)\boptional\b|let `make bootstrap`")

    def test_prepare_never_suggests_creating_an_unreadable_or_foreign_topic(self):
        for topic in (
            {"error": "An error occurred (AccessDenied) when calling the ListTagsForResource operation"},
            {"Tags": [{"Key": "Project", "Value": "someone-else"}]},
        ):
            with self.subTest(topic=topic):
                output = self.run_prepare(topic, succeeds=False)
                self.assertIn("sns:ListTagsForResource" if "error" in topic else "Check the topic's ownership", output)
                self.assertNotIn("sns create-topic", output)

    def test_prepare_skips_topic_creation_when_billing_knows_the_key(self):
        missing = {"error": "An error occurred (ResourceNotFound) when calling the ListTagsForResource operation"}
        for status, advice in (
            ("Active", "Active. No action needed."),
            ("Inactive", "Inactive. Run `make bootstrap` to activate it."),
        ):
            with self.subTest(status=status):
                billing = {"CostAllocationTags": [
                    {"TagKey": "mahdibm-materials-costs", "Status": status},
                    {"TagKey": "mahdibm-materials-session-costs", "Status": status},
                ]}
                output = self.run_prepare(missing, succeeds=True, billing=billing)
                self.assertIn(advice, output)
                self.assertNotIn("sns create-topic", output)

    def test_prepare_distinguishes_billing_access_errors_from_missing_keys(self):
        output = self.run_prepare(
            {"error": "An error occurred (ResourceNotFound) when calling the ListTagsForResource operation"},
            succeeds=True,
            billing={"error": "AccessDeniedException: ce:ListCostAllocationTags"},
        )
        self.assertIn("AccessDeniedException", output)
        self.assertNotIn("sns create-topic", output)
        self.assertIn("Cost tag check failed.", output)
        self.assertIn("retry `make prepare-for-bootstrap`", output)
        self.assertNotIn("Waiting for AWS.", output)

    def test_config_is_required_before_aws_for_machine_lists_and_new_sessions(self):
        config = self.root / "config.json"
        login_error = {"error": "ExpiredToken"}
        self.responses["get-caller-identity"] = {"first": login_error, "then": login_error}
        login_call = self.root / "get-caller-identity.called"
        settings = json.loads((ANSIBLE.parent / "config.json").read_text())
        for content, message in (
            (None, "as JSON"),
            ("{", "as JSON"),
            ("[]", "must contain a JSON object"),
            ("{}", "is a required property"),
            (json.dumps({**settings, "extra": 0}), "Additional properties"),
            (json.dumps({**settings, "root_volume_size_gib": True}), "is not of type 'integer'"),
            (json.dumps({**settings, "root_volume_size_gib": "20"}), "is not of type 'integer'"),
            (json.dumps({**settings, "root_volume_size_gib": 20.5}), "is not of type 'integer'"),
            (json.dumps({**settings, "root_volume_size_gib": 15}), "less than the minimum of 16"),
            (json.dumps({**settings, "root_volume_size_gib": 65537}), "greater than the maximum of 65536"),
        ):
            with self.subTest(content=content):
                if content is not None:
                    config.write_text(content)
                output = self.run_playbook("playbooks/machines.yml", succeeds=False, bench_config_file=str(config))
                self.assertIn(str(config), output)
                self.assertIn(message, output)
                self.assertFalse(login_call.exists(), output)

        config.unlink()
        variables = {"session": "ci", "bench_config_file": str(config)}
        output = self.run_playbook("playbooks/up.yml", succeeds=False, bench_options={"type": "c8g.xlarge"}, **variables)
        self.assertIn(f"Could not read {config} as JSON.", output)
        self.assertFalse(login_call.exists(), output)

        config.write_text(json.dumps(settings))
        output = self.run_playbook("playbooks/up.yml", succeeds=False, bench_options={"type": "c8g.xlarge"}, **variables)
        self.assertIn("bootstrap.alerts_email", output)
        self.assertIn("make bootstrap", output)
        self.assertFalse(login_call.exists(), output)
        (self.root / "config.local.json").write_text(json.dumps({
            "bootstrap": {"alerts_email": "private @example.org"},
        }))
        output = self.run_playbook("playbooks/up.yml", succeeds=False, bench_options={"type": "c8g.xlarge"}, **variables)
        self.assertIn("bootstrap.alerts_email", output)
        self.assertNotIn("private @example.org", output)
        self.assertFalse(login_call.exists(), output)

        output = self.run_playbook(
            "playbooks/up.yml", succeeds=False, bench_options={}, bench_session_exists=True,
            bench_session_outputs={"image": {"mode": "ami"}}, **variables,
        )
        self.assertIn("No active AWS login", output)
        self.assertTrue(login_call.exists(), output)
