import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ANSIBLE = Path(__file__).resolve().parents[1] / "ansible"
AWS = """#!/usr/bin/env python3
import json
import os
import sys

operation = sys.argv[2]
responses = json.loads(os.environ["TEST_RESPONSES"])
if operation not in responses:
    sys.exit("Unexpected AWS call: " + operation)
response = responses[operation]
if "--quota-code" in sys.argv and isinstance(response, dict):
    quota_code = sys.argv[sys.argv.index("--quota-code") + 1]
    response = response.get(quota_code, response)
if isinstance(response, dict) and "error" in response:
    sys.exit(response["error"])
print(response if isinstance(response, str) else json.dumps(response))
"""


class PreflightTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        aws = self.root / "aws"
        aws.write_text(AWS)
        aws.chmod(0o700)
        self.responses = {
            "get-caller-identity": {"Account": "123456789012"},
            "get": "us-east-2",
        }

    def run_playbook(self, playbook, *, succeeds, **variables):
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
            },
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, succeeds, output)
        return output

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
        for state in ("running", "pending", "terminated"):
            with self.subTest(state=state):
                self.responses["describe-instances"] = [state, None, None]
                output = self.run_playbook(
                    "playbooks/status.yml", succeeds=True, bench_session_exists=True,
                    bench_session_outputs=session, bench_session_dir=str(self.root), bench_seconds_left=3723,
                )
                self.assertIn("$0.1068", output)
                self.assertIn("(01:00:00 UTC)", output)
                if state == "running":
                    self.assertRegex(output, r"──── \d{4}-\d\d-\d\d \d\d:\d\d:\d\d \S+ \(\d\d:\d\d:\d\d UTC\) ────")
                    self.assertIn("UTC) ──── The instance is up. You're still being billed for it.", output)
                    self.assertIn("Time left: 1h 2m 3s", output)
                else:
                    self.assertNotIn("being billed", output)

    def test_down_checks_aws_before_reporting_cleanup(self):
        self.responses.update({"describe-instances": [], "describe-volumes": [], "list-schedules": []})
        output = self.run_playbook("playbooks/down.yml", succeeds=True, bench_session_dir=str(self.root / "session"))
        self.assertLess(output.index("Checking AWS for anything left behind"), output.index("Session cleanup complete."))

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

    def test_unbootstrap_protects_a_session_even_without_local_files(self):
        self.responses.update({"describe-instances": [], "describe-volumes": [], "list-schedules": [["terminate", "ENABLED"]]})
        output = self.run_playbook("playbooks/check-bootstrap.yml", succeeds=False, bootstrap_action="unbootstrap")
        self.assertIn("make down", output)
        self.responses["list-schedules"] = []
        self.run_playbook("playbooks/check-bootstrap.yml", succeeds=True, bootstrap_action="unbootstrap")

    def test_unconfirmed_termination_blocks_setup_but_allows_status(self):
        playbook = self.root / "schedule.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/check-termination-schedule.yml\n"
        )
        self.responses["get-schedule"] = {"error": "ResourceNotFoundException"}
        output = self.run_playbook(playbook, succeeds=False)
        self.assertIn("AWS termination is unconfirmed", output)
        self.run_playbook(playbook, succeeds=True, schedule_required=False)

    def test_only_the_configured_email_counts(self):
        topic = "arn:aws:sns:us-east-2:123456789012:mahdibm-materials-alerts"
        rule = "arn:aws:events:us-east-2:123456789012:rule/mahdibm-materials-spot-interruptions"
        policy = {"Statement": [{
            "Sid": "SpotInterruptions", "Effect": "Allow", "Action": "SNS:Publish",
            "Principal": {"Service": "events.amazonaws.com"}, "Resource": topic,
            "Condition": {"ArnEquals": {"aws:SourceArn": rule}},
        }]}
        self.responses["get-topic-attributes"] = {"Attributes": {"Policy": json.dumps(policy), "SubscriptionsConfirmed": "1"}}
        self.responses["list-subscriptions-by-topic"] = ["other@example.org"]
        (self.root / "bootstrap").mkdir()
        (self.root / "bootstrap/terraform.tfvars.json").write_text('{"alerts_email": "alerts@example.org"}')
        playbook = self.root / "confirm.yml"
        playbook.write_text(
            "- hosts: localhost\n  gather_facts: false\n  tasks:\n"
            f"    - ansible.builtin.import_tasks: {ANSIBLE}/tasks/ensure-bootstrapped.yml\n"
        )
        account = dict(bench_account_id="123456789012", bench_region="us-east-2")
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
        self.assertIn("Spot Instances: 0 vCPUs", output)
        self.assertIn("On-Demand Instances: 0 vCPUs", output)
        self.assertIn("Spot Instance quota is zero", output)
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
        self.assertIn(
            "make aws ARGS='sns create-topic --name mahdibm-materials-alerts --tags "
            "Key=Project,Value=mahdibm-materials Key=ManagedBy,Value=terraform "
            "Key=mahdibm-materials-costs,Value=bootstrap --region us-east-2'",
            output,
        )
        self.assertEqual(output.count("--desired-value 96 "), 2, output)
        self.assertIn("We recommend Spot Instances for these benchmarks because they usually cost less.", output)
        self.assertIn("iam create-service-linked-role --aws-service-name spot.amazonaws.com", output)
        self.assertIn("let `make bootstrap` create the topic later", output)

    def test_prepare_recognizes_the_tagged_topic(self):
        tags = [
            {"Key": "mahdibm-materials-costs", "Value": "bootstrap"},
            {"Key": "ManagedBy", "Value": "terraform"},
            {"Key": "Project", "Value": "mahdibm-materials"},
        ]
        output = self.run_prepare({"Tags": tags}, succeeds=True)
        self.assertNotIn("sns create-topic", output)
        self.assertNotIn("iam create-service-linked-role", output)
        self.assertIn("Spot Instances are enabled for this setup.", output)
        self.assertIn("Waiting for AWS.", output)
        self.assertIn("run `make prepare-for-bootstrap` again", output)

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
            ("Active", "Cost tag ready. No action needed."),
            ("Inactive", "Cost tag inactive. `make bootstrap` will request activation"),
        ):
            with self.subTest(status=status):
                billing = {"CostAllocationTags": [{"TagKey": "mahdibm-materials-costs", "Status": status}]}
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
