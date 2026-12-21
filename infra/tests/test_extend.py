import json
import os
import subprocess
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from infra.tests.test_offers import price_list
from infra.tests.test_preflight import ANSIBLE, AWS


TERRAFORM = """#!/usr/bin/env python3
import os
import sys

arguments = [argument for argument in sys.argv[1:] if not argument.startswith("-chdir=")]
if arguments == ["state", "list"]:
    print("aws_instance.bench")
elif arguments == ["output", "-no-color", "-json"]:
    print(os.environ["TEST_TERRAFORM_OUTPUTS"])
else:
    sys.exit("Unexpected Terraform call: " + " ".join(arguments))
"""


class ExtendTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        for name, script in (("aws", AWS), ("terraform", TERRAFORM), ("ssh", "#!/usr/bin/env bash\nexit 255\n")):
            executable = self.root / name
            executable.write_text(script)
            executable.chmod(0o700)
        self.inventory = self.root / "benchmark.yml"
        self.inventory.write_text("benchmark:\n  hosts:\n    bench:\n")
        (self.root / "terraform.tfstate").touch()
        self.saved = self.root / "terraform.tfvars.json"
        self.marker = self.root / "extend.tfvars.json"

    def run_extend(self, *, saved, aws, succeed, marker=None, additional_hours=1, schedule_matches=True, legacy_disk=None):
        self.saved.write_text(json.dumps({**saved, "ssh_cidrs": ["192.0.2.1/32"]}))
        if marker is not None:
            self.marker.write_text(json.dumps({**marker, "ssh_cidrs": ["192.0.2.2/32"]}))
        deadline = datetime.now(UTC).replace(microsecond=0) + timedelta(**aws)
        schedule_deadline = deadline if schedule_matches else deadline - timedelta(hours=1)
        outputs = {
            "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2a",
            "instance_id": "i-bench", "instance_type": "c9gd.medium", "public_ip": "192.0.2.3",
            **aws, "market": "on-demand", "hourly_price_usd": "0.05",
            "additional_prices": {"disk_hourly_usd": "0.002150537634408602150537634409", "ipv4_hourly_usd": "0.005"},
            "deadline_unix": int(deadline.timestamp()), "deadline_calendar": deadline.strftime("%Y-%m-%d %H:%M:%S"),
        }
        responses = {
            "get-caller-identity": {"Account": "123456789012"},
            "get": "us-east-2",
            "list-sessions": [],
            "describe-instances": ["running", None, None],
            "get-schedule": {
                "State": "ENABLED", "FlexibleTimeWindow": {"Mode": "OFF"},
                "ScheduleExpression": f"at({schedule_deadline:%Y-%m-%dT%H:%M:%S})",
                "Target": {
                    "Arn": "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances",
                    "RoleArn": "arn:aws:iam::123456789012:role/mahdibm-materials-scheduler",
                    "Input": json.dumps({"InstanceIds": ["i-bench"]}),
                },
            },
        }
        variables = {
            "bench_options": {"additional_hours": additional_hours},
            "bench_terraform_dir": str(self.root),
            "bench_session_dir": str(self.root),
            "ansible_ssh_executable": str(self.root / "ssh"),
        }
        if legacy_disk:
            variables["bench_recorded_volume_size_gib"] = legacy_disk
            del outputs["additional_prices"]
            responses["get-products AmazonEC2"] = price_list(("USE2-EBS:VolumeUsage.gp3", "GB-Mo", "0.08"))
            responses["get-products AmazonVPC"] = price_list(("USE2-PublicIPv4:InUseAddress", "Hrs", "0.005"))
        result = subprocess.run(
            [
                "ansible-playbook", "-i", "inventory/benchmark.yml", "-i", str(self.inventory),
                "playbooks/extend.yml", "-e", json.dumps(variables),
            ],
            cwd=ANSIBLE, text=True, capture_output=True,
            env={
                **os.environ,
                "ANSIBLE_CONFIG": str(ANSIBLE / "ansible.cfg"),
                "ANSIBLE_NOCOLOR": "1",
                "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                "BENCH_SESSION_NAME": "default",
                "TF_WORKSPACE": "default",
                "TEST_RESPONSES": json.dumps(responses),
                "TEST_AWS_ARGUMENTS": "{}",
                "TEST_TERRAFORM_OUTPUTS": json.dumps({key: {"value": value} for key, value in outputs.items()}),
            },
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, succeed, output)
        return output

    def test_retry_after_recording_finishes_without_adding_hours(self):
        (self.root / "hardware.json").write_text(json.dumps({
            "type": "c9gd.medium", "architectures": ["arm64"], "metal": False, "vcpus": 1,
            "memory": 2048, "processor": "AWS Graviton5",
        }))
        curl = self.root / "curl"
        curl.write_text("#!/usr/bin/env bash\nexit 1\n")
        curl.chmod(0o700)
        output = self.run_extend(saved={"hours": 3}, aws={"hours": 3}, marker={"hours": 3}, succeed=True)
        self.assertIn("Session already extended. No more time added.", output)
        self.assertIn("c9gd.medium · AWS Graviton5 · arm64 · 1 vCPU · 2 GiB RAM · PMU:", output)
        self.assertIn("TOTAL SESSION COST · 3 h", output)
        self.assertNotIn("Extension (1 h)", output)
        self.assertEqual(json.loads(self.saved.read_text()), {"hours": 3, "ssh_cidrs": ["192.0.2.1/32"]})
        self.assertFalse(self.marker.exists())

    def test_recorded_retry_preserves_the_marker_if_aws_has_a_different_deadline(self):
        output = self.run_extend(saved={"hours": 3}, aws={"hours": 3}, marker={"hours": 3}, succeed=False, schedule_matches=False)
        self.assertIn("AWS termination is unconfirmed", output)
        self.assertTrue(self.marker.exists())

    def test_new_and_earlier_interrupted_extensions_still_prepare_the_target(self):
        for aws, marker, message in (
            ({"minutes": 120}, None, "Will extend the session by 1 h"),
            ({"minutes": 120}, {"minutes": 180}, "Will extend the session by 1 h"),
            ({"minutes": 180}, {"minutes": 180}, r"Will finish the interrupted extension to .+ without adding more time\."),
        ):
            with self.subTest(aws=aws, marker=marker):
                output = self.run_extend(saved={"minutes": 120}, aws=aws, marker=marker, succeed=False)
                self.assertRegex(output, message)
                self.assertIn("TOTAL SESSION COST · 3 h", output)
                self.assertRegex(output, r"Estimated\s+\$0\.1500\s+\$0\.0215\s+\$0\.1715")
                self.assertIn("Extension (1 h) · Estimated $0.0572 · Maximum $0.0572 (included above)", output)
                self.assertIn("Could not reach the instance", output)

    def test_extension_prices_the_recorded_disk_when_legacy_outputs_lack_size_and_rates(self):
        output = self.run_extend(saved={"hours": 2}, aws={"hours": 2}, succeed=False, legacy_disk=30)
        self.assertRegex(output, r"30 GiB gp3 disk ~\$0\.003[2-6]/h · Public IPv4 \$0\.0050/h")
        self.assertNotIn("unavailable", output)
        self.assertIn("Could not reach the instance", output)

    def test_extension_rejects_less_than_the_minimum(self):
        output = self.run_extend(saved={"hours": 2}, aws={"hours": 2}, additional_hours="0.32999", succeed=False)
        self.assertIn("at least 20 minutes", output)

    def test_minimum_extension_can_resume_on_a_legacy_session(self):
        for aws, message in (
            ({"hours": 2}, "Will extend the session by 20 min"),
            ({"minutes": 140}, r"Will finish the interrupted extension to .+ without adding more time\."),
        ):
            with self.subTest(aws=aws):
                output = self.run_extend(saved={"hours": 2}, aws=aws, additional_hours="0.33", succeed=False)
                self.assertRegex(output, message)
                self.assertIn("TOTAL SESSION COST · 2 h 20 min", output)
                self.assertIn("Extension (20 min) · Estimated", output)
                self.assertIn("Could not reach the instance", output)

    def test_extension_near_the_cap_suggests_waiting_for_the_minimum(self):
        output = self.run_extend(
            saved={"minutes": 1785}, aws={"minutes": 1785}, additional_hours="0.33", succeed=False,
        )
        self.assertIn("--additional-hours 0.33", output)
        self.assertIn("Wait until 29 h 40 min", output)
        self.assertIn("Adding 20 min", output)
