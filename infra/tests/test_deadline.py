import json
import unittest
from unittest.mock import patch

from infra.ansible.playbooks.filter_plugins.deadline import bench_display_time_left, bench_schedule_error


class TimeLeftTests(unittest.TestCase):
    def test_time_left_includes_seconds_until_the_deadline(self):
        self.assertEqual(bench_display_time_left(3723), "1h 2m 3s")
        self.assertEqual(bench_display_time_left(1), "0h 0m 1s")
        self.assertEqual(bench_display_time_left(0), "passed")
        self.assertEqual(bench_display_time_left(-1), "passed")


class TerminationScheduleTests(unittest.TestCase):
    def setUp(self):
        self.session = {"account_id": "123456789012", "instance_id": "i-bench", "deadline_unix": 1893459600}
        self.schedule = {
            "State": "ENABLED",
            "ScheduleExpression": "at(2030-01-01T01:00:00)",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "Target": {
                "Arn": "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances",
                "RoleArn": "arn:aws:iam::123456789012:role/bench-scheduler",
                "Input": json.dumps({"InstanceIds": ["i-bench"]}),
            },
        }

    def error(self, pending=0):
        return bench_schedule_error(json.dumps(self.schedule), self.session, "bench", pending)

    def test_only_a_pending_retry_accepts_the_original_deadline(self):
        self.assertEqual(self.error(), "")
        self.schedule["ScheduleExpression"] = "at(2030-01-01T00:00:00)"
        self.assertTrue(self.error())
        self.assertEqual(self.error(pending=1), "")
        self.assertTrue(self.error(pending=2))

    def test_disabled_mistimed_and_misdirected_schedules(self):
        for field, value in (
            ("State", "DISABLED"), ("ScheduleExpressionTimezone", "Asia/Tehran"),
            ("FlexibleTimeWindow", {"Mode": "FLEXIBLE"}),
        ):
            with self.subTest(field=field), patch.dict(self.schedule, {field: value}):
                self.assertTrue(self.error())
        for field, value in (
            ("Arn", "wrong"), ("RoleArn", "wrong"), ("Input", "invalid"),
            ("Input", json.dumps({"InstanceIds": ["i-bench", "i-other"]})),
        ):
            with self.subTest(field=field), patch.dict(self.schedule["Target"], {field: value}):
                self.assertTrue(self.error())
