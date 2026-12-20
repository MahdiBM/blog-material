import json
import unittest
from unittest.mock import patch

from infra.ansible.playbooks.filter_plugins.deadline import (
    bench_display_time_left, bench_extension_allowed, bench_hours_argument, bench_minutes, bench_schedule_error,
)


class TimeLeftTests(unittest.TestCase):
    def test_decimal_hours_round_up_to_whole_minutes(self):
        for hours, minutes in (
            ("0", 0), ("0.27382", 0), ("0.32999", 0), ("0.33", 20), ("0.34", 21), ("0.35", 21),
            ("0.35001", 22), ("0.5", 30), ("0.50001", 31),
            ("1.1", 66), ("1.10001", 67), ("30", 1800),
        ):
            with self.subTest(hours=hours):
                self.assertEqual(bench_minutes(hours, 0.33), minutes)

    def test_suggested_extension_never_rounds_to_a_different_minute(self):
        for minutes in range(20, 1801):
            self.assertEqual(bench_minutes(bench_hours_argument(minutes), 0.33), minutes)

    def test_time_left_includes_seconds_until_the_deadline(self):
        self.assertEqual(bench_display_time_left(3723), "1h 2m 3s")
        self.assertEqual(bench_display_time_left(1), "0h 0m 1s")
        self.assertEqual(bench_display_time_left(0), "passed")
        self.assertEqual(bench_display_time_left(-1), "passed")


class ExtensionPlanTests(unittest.TestCase):
    def test_only_the_original_session_can_upgrade_alert_text(self):
        for address, before, after in (
            ("aws_cloudwatch_metric_alarm.schedule_errors",
             {"alarm_description": "make down"}, {"alarm_description": "make down ARGS='--name default'"}),
            ("aws_cloudwatch_event_target.spot_interruptions[0]",
             {"input_transformer": [{"input_template": "make down"}]},
             {"input_transformer": [{"input_template": "make down ARGS='--name default'"}]}),
        ):
            with self.subTest(address=address):
                change = {"actions": ["update"], "before": before, "after": after}
                plan = [{"address": address, "change": change}]
                self.assertTrue(bench_extension_allowed(plan, "default"))
                self.assertFalse(bench_extension_allowed(plan, "arm"))
                with patch.dict(after, {"arn": "different"}):
                    self.assertFalse(bench_extension_allowed(plan, "default"))
                with patch.dict(change, {"actions": ["delete", "create"]}):
                    self.assertFalse(bench_extension_allowed(plan, "default"))

    def test_extensions_keep_the_deadline_allowlist(self):
        plan = [{"address": "aws_scheduler_schedule.terminate", "change": {"actions": ["update"]}}]
        self.assertTrue(bench_extension_allowed(plan, "arm"))
        for address in ("aws_scheduler_schedule.reminder[0]", "aws_instance.bench"):
            with self.subTest(address=address):
                deletion = {"address": address, "change": {"actions": ["delete"]}}
                self.assertFalse(bench_extension_allowed([*plan, deletion], "default"))
                self.assertFalse(bench_extension_allowed([*plan, deletion], "arm"))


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
        self.assertEqual(self.error(pending=60), "")
        self.assertTrue(self.error(pending=120))
        self.schedule["ScheduleExpression"] = "at(2030-01-01T00:43:00)"
        self.assertEqual(self.error(pending=17), "")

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
            ("Input", json.dumps({"InstanceIds": ["i-bench"], "DryRun": True})),
            ("Input", json.dumps({"InstanceIds": ["i-bench"], "Force": True})),
        ):
            with self.subTest(field=field), patch.dict(self.schedule["Target"], {field: value}):
                self.assertTrue(self.error())
