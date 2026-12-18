import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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
if operation == "get-products":
    service = sys.argv[sys.argv.index("--service-code") + 1]
    if operation + " " + service in responses:
        operation += " " + service
for fragment in json.loads(os.environ["TEST_AWS_ARGUMENTS"]).get(operation, []):
    if not any(fragment in argument for argument in sys.argv[3:]):
        sys.exit("Missing AWS argument: " + fragment)
if operation not in responses:
    sys.exit("Unexpected AWS call: " + operation)
response = responses[operation]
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
                "-e", json.dumps({"bench_terraform_dir": str(self.root), **variables}),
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

    def test_disk_and_ipv4_pricing_before_launch(self):
        playbook = self.root / "estimate.yml"
        playbook.write_text(
            "- hosts: localhost\n  connection: local\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/read-config.yml\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/estimate-session-cost.yml\n"
            "      vars:\n"
            "        cost_inputs:\n"
            "          market: spot\n          instance_type: t3.micro\n          hours: 3\n"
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
        variables = {"bench_region": "us-east-2", "bench_infra_dir": str(self.root), "cost_interruption": "<5%"}
        config = self.root / "config.json"
        config.write_text('{"root_volume_size_gib": 20}')
        output = self.run_playbook(playbook, succeeds=True, **variables)
        self.assertEqual(output.count("20 GiB gp3 disk ~$"), 2)
        self.assertRegex(output, r"Estimated\s+\$0\.0159\s+\$0\.0215\s+\$0\.0374")
        self.assertIn("Spot price when scheduled in us-east-2a: $0.0053/h", output)
        self.assertIn("surplus credits", output)
        self.assertNotIn("unavailable", output)

        config.write_text('{"root_volume_size_gib": 32}')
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

    def test_status_without_local_state_suggests_how_to_start(self):
        output = self.run_playbook("playbooks/status.yml", succeeds=True)
        self.assertIn("No session recorded in this checkout", output)
        self.assertIn("make list-machines", output)

    def test_status_reports_billing_only_for_running_instances(self):
        session = {
            "account_id": "123456789012", "region": "us-east-2", "availability_zone": "us-east-2a",
            "instance_id": "i-bench", "instance_type": "c9gd.medium", "public_ip": "192.0.2.1",
            "hours": 2, "market": "on-demand", "hourly_price_usd": "0.0534",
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
            "hours": 2, "market": "on-demand", "hourly_price_usd": "1.25",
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
                "hours": 2, "market": "spot", "hourly_price_usd": "0.0534",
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

    def test_bootstrap_reports_the_correct_login_for_expired_credentials(self):
        for error, command in (("ExpiredToken", "login"), ("SSO session expired", "sso login")):
            with self.subTest(error=error):
                self.responses["get-caller-identity"] = {"error": error}
                output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="bootstrap")
                self.assertIn(f"make aws ARGS='{command}'", output)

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
                self.run_playbook("playbooks/check-bootstrap.yml", succeeds=True, bootstrap_action="bootstrap")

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

    def recorded_instance(self):
        terraform = self.root / "terraform"
        state = {"resources": [{
            "mode": "managed", "type": "aws_instance", "name": "bench",
            "instances": [{"attributes": {"id": "i-test", "arn": "arn:aws:ec2:us-east-2:123456789012:instance/i-test"}}],
        }]}
        terraform.write_text(f"#!/usr/bin/env bash\n[ \"$2\" = state ] && [ \"$3\" = pull ] || exit 1\nprintf '%s\\n' '{json.dumps(state)}'\n")
        terraform.chmod(0o700)
        tags = [
            {"Key": "Project", "Value": "mahdibm-materials"},
            {"Key": "mahdibm-materials-session-costs", "Value": "ci"},
        ]
        self.responses.update({
            "describe-instances": {"scoped": [], "by-id": [{"InstanceId": "i-test", "Tags": tags, "State": {"Name": "running"}}]},
            "describe-volumes": [], "list-schedules": [], "list-schedule-groups": [],
        })
        selected = {
            "session": "ci", "bench_session_exists": True, "bench_preflight_only": True,
            "bench_session_outputs": {"account_id": "123456789012", "region": "us-east-2", "session_name": "ci"},
            "bench_session_dir": str(self.root / "session"),
        }
        return selected, tags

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

    def test_new_launch_requires_the_current_policy_and_configured_email(self):
        topic = "arn:aws:sns:us-east-2:123456789012:mahdibm-materials-alerts"
        rule = "arn:aws:events:us-east-2:123456789012:rule/mahdibm-materials-spot-interruptions"
        alarm = "arn:aws:cloudwatch:us-east-2:123456789012:alarm:mahdibm-materials-schedule-errors"
        policy = {"Statement": [{
            "Sid": "SpotInterruptions", "Effect": "Allow", "Action": "SNS:Publish",
            "Principal": {"Service": "events.amazonaws.com"}, "Resource": topic,
            "Condition": {"ArnLike": {"aws:SourceArn": [rule, rule.replace("interruptions", "session-*")]}},
        }, {
            "Sid": "CloudWatchAlarms", "Effect": "Allow", "Action": "SNS:Publish",
            "Principal": {"Service": "cloudwatch.amazonaws.com"}, "Resource": topic,
            "Condition": {"ArnLike": {"aws:SourceArn": [alarm, alarm + "-*"]}, "StringEquals": {"aws:SourceAccount": "123456789012"}},
        }]}
        self.responses["list-subscriptions-by-topic"] = ["other@example.org"]
        (self.root / "bootstrap").mkdir()
        policy_id = (ANSIBLE.parent / "terraform/bootstrap/policy-id.txt").read_text().strip()
        (self.root / "bootstrap/policy-id.txt").write_text(policy_id + "\n")
        (self.root / "bootstrap/terraform.tfvars.json").write_text('{"alerts_email": "alerts@example.org"}')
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
        self.assertIn("Subscription Confirmation", output)
        self.assertNotIn("other@example.org", output)
        self.responses["list-subscriptions-by-topic"].append("alerts@example.org")
        self.run_playbook(playbook, succeeds=True, **account)
        self.responses["list-subscriptions-by-topic"] = {"error": "AccessDenied"}
        output = self.run_playbook(playbook, succeeds=False, **account)
        self.assertIn("Check sns:ListSubscriptionsByTopic access", output)
        self.assertIn("retry `make up", output)
        self.assertNotIn("Subscription Confirmation", output)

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
        retry = "make up ARGS='-n ci -t c9gd.medium -H 2 -m spot --zone=us-east-2c -- -vv'"
        for leftovers in ([], [["vol-left", "available", []]]):
            with self.subTest(leftovers=leftovers):
                output, calls = self.run_launch(leftovers=leftovers)
                self.assertEqual(calls.count("apply"), 8, output)
                for attempt in range(2, 9):
                    self.assertIn(
                        "InsufficientInstanceCapacity · EC2 has no capacity for c9gd.medium in us-east-2a · "
                        f"next launch attempt {attempt} in 0s (4 min limit)",
                        output,
                    )
                self.assertNotIn("192.0.2.1", output)
                self.assertNotIn("Unrelated Terraform stdout", output)
                self.assertNotIn("Waiting for EC2 to confirm termination", output)
                cleanup = output.index("Using the AWS profile")
                self.assertLess(output.index("Server.InsufficientInstanceCapacity: test <IP>"), cleanup)
                self.assertLess(output.index("Reached the limit of 8 launch attempts."), cleanup)
                self.assertLess(output.index("Terraform allows up to 3 attempts per EC2 request."), cleanup)
                self.assertEqual((self.root / "session").exists(), bool(leftovers))
                if leftovers:
                    self.assertIn("Could not verify cleanup", output)
                    self.assertNotIn("make up ARGS=", output)
                else:
                    self.assertIn("Try us-east-2c at $0.0500/h", output)
                    self.assertIn("Verified that no session resources remain", output)
                    self.assertLess(cleanup, output.index(retry))
                    for market in ("spot", "on-demand"):
                        self.assertIn(f"make up ARGS='-n ci -t c9gd.medium -H 2 -m {market} --zone=us-east-2a -- -vv'", output)
                    self.assertIn("--market on-demand", output)
                    self.assertRegex(output, r"On-Demand[^\n]*\$0\.2500/h")
                    self.assertIn("make list-machines", output)

    def test_failed_on_demand_launch_suggests_retry_and_other_types(self):
        output, _ = self.run_launch(market="on-demand", up_capacity_deadline=0, up_other_offers=[])
        self.assertIn("make up ARGS='-n ci -t c9gd.medium -H 2 -m on-demand --zone=us-east-2a -- -vv'", output)
        self.assertIn("make list-machines", output)
        self.assertNotIn("--market on-demand", output)
        self.assertNotIn("Try us-east-2c", output)

    def test_launch_can_recover_on_the_next_attempt(self):
        output, calls = self.run_launch(later_error="", succeeds=True)
        self.assertEqual(calls.count("apply"), 2, output)
        self.assertIn("next launch attempt 2 in 0s (4 min limit)", output)
        self.assertIn("You're now being billed for it.", output)
        self.assertNotIn("Cleaning up the failed launch", output)
        self.assertTrue((self.root / "session").exists())

    def test_launch_reports_when_the_deadline_stops_capacity_retries(self):
        output, calls = self.run_launch(
            up_capacity_deadline="{{ 0 if up_launch.attempts >= 5 else now().timestamp() + 240 }}",
        )
        self.assertEqual(calls.count("apply"), 5, output)
        self.assertIn("next launch attempt 5 in 0s (4 min limit)", output)
        self.assertNotIn("next launch attempt 6", output)
        self.assertIn("Launch attempt 5 failed. No time to retry within the 4 min limit.", output)
        self.assertNotIn("Reached the limit of 8 launch attempts.", output)
        self.assertLess(output.index("Terraform allows up to 3 attempts per EC2 request."), output.index("exceeded maximum number of attempts, 3"))

    def test_launch_does_not_retry_other_errors_or_after_the_capacity_deadline(self):
        for error, variables in (
            ("UnauthorizedOperation", {"apply_error": "Error: UnauthorizedOperation"}),
            ("Server.InsufficientInstanceCapacity", {"up_capacity_deadline": 0}),
        ):
            with self.subTest(error=error):
                output, calls = self.run_launch(**variables)
                self.assertEqual(calls.count("apply"), 1, output)
                self.assertIn(error, output)
                self.assertNotIn("next launch attempt", output)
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
        self.assertIn("next launch attempt 2 in 0s (4 min limit)", output)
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
                self.assertEqual(output.count(f"--desired-value {expected} "), 2, output)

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
        self.assertIn("request for 96 vCPUs. After approval, request 192", output)
        self.assertIn("request for 192 vCPUs. After approval, request 384", output)
        self.assertIn("--quota-code L-34B43A08 --desired-value 192 ", output)
        self.assertIn("--quota-code L-1216C47A --desired-value 384 ", output)
        advice = output.index("Skip the On-Demand quota increase if you only plan to use Spot Instances.")
        self.assertLess(output.index("On-Demand Instances (384 vCPUs)"), advice)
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
        self.assertIn(
            "make aws ARGS='sns create-topic --name mahdibm-materials-alerts --tags "
            "Key=Project,Value=mahdibm-materials Key=ManagedBy,Value=terraform "
            "Key=mahdibm-materials-costs,Value=bootstrap Key=mahdibm-materials-session-costs,Value=bootstrap --region us-east-2'",
            output,
        )
        self.assertEqual(output.count("--desired-value 96 "), 2, output)
        self.assertIn("We recommend Spot Instances for these benchmarks because they usually cost less.", output)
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
        keys_error = "exactly one key, root_volume_size_gib"
        size_error = "a whole number from 8 to 65536"
        for content, message in (
            (None, "as JSON"),
            ("{", "as JSON"),
            ("[]", keys_error),
            ("{}", keys_error),
            ('{"root_volume_size_gib": 20, "extra": 0}', keys_error),
            ('{"root_volume_size_gib": true}', size_error),
            ('{"root_volume_size_gib": "20"}', size_error),
            ('{"root_volume_size_gib": 20.5}', size_error),
            ('{"root_volume_size_gib": 7}', size_error),
            ('{"root_volume_size_gib": 65537}', size_error),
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

        output = self.run_playbook("playbooks/up.yml", succeeds=False, bench_options={}, bench_session_exists=True, **variables)
        self.assertIn("No active AWS login", output)
        self.assertTrue(login_call.exists(), output)
