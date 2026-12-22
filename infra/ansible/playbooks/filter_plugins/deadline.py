import json
import re
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from math import ceil


def bench_minutes(hours, minimum_hours=0):
    hours = str(hours)
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,2})(?:\.[0-9]+)?", hours):
        return 0
    hours = Decimal(hours)
    return ceil(hours * 60) if hours >= Decimal(str(minimum_hours)) else 0


def bench_hours_argument(minutes):
    hours = (Decimal(minutes) / 60).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return format(hours.normalize(), "f")


def bench_session_in_minutes(session):
    if "hours" not in session:
        return session
    session = dict(session)
    session["minutes"] = bench_minutes(session.pop("hours"))
    return session


def bench_display_time(unix):
    utc = datetime.fromtimestamp(int(unix), UTC)
    return f"{utc.astimezone():%Y-%m-%d %H:%M:%S %Z} ({utc:%H:%M:%S} UTC)"


def bench_display_time_left(seconds):
    seconds = int(seconds)
    if seconds <= 0:
        return "passed"
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours}h {minutes}m {seconds}s"


def bench_schedule_error(raw, session, project, pending_minutes=0):
    try:
        schedule = json.loads(raw)
        target = schedule["Target"]
        payload = json.loads(target["Input"])
    except (KeyError, TypeError, ValueError):
        return "The termination schedule has no usable target."

    if schedule.get("State") != "ENABLED":
        return "The termination schedule is disabled."
    window = schedule.get("FlexibleTimeWindow")
    if not isinstance(window, dict) or window.get("Mode") != "OFF":
        return "The termination schedule has a flexible time window."
    if target.get("Arn") != "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances":
        return "The schedule does not call EC2 TerminateInstances."
    if target.get("RoleArn") != f"arn:aws:iam::{session['account_id']}:role/{project}-scheduler":
        return "The termination schedule uses a different IAM role."
    if payload != {"InstanceIds": [session["instance_id"]]}:
        return f"The termination request must contain only the ID of {session['instance_id']}."

    deadline = datetime.fromtimestamp(int(session["deadline_unix"]), UTC)
    expected = {f"at({deadline:%Y-%m-%dT%H:%M:%S})"}
    if pending_minutes:
        previous = datetime.fromtimestamp(int(session["deadline_unix"]) - int(pending_minutes) * 60, UTC)
        expected.add(f"at({previous:%Y-%m-%dT%H:%M:%S})")

    when = schedule.get("ScheduleExpression")
    zone = schedule.get("ScheduleExpressionTimezone", "UTC")
    if not isinstance(when, str) or when not in expected or zone != "UTC":
        return f"AWS reports {when} {zone}. Expected termination at {deadline:%Y-%m-%d %H:%M:%S} UTC."
    return ""


def bench_extension_allowed(changes, name):
    for resource in changes:
        address = resource["address"]
        change = resource["change"]
        if change["actions"] != ["update"]:
            return False
        if address in ("time_offset.deadline", "aws_scheduler_schedule.terminate", "aws_scheduler_schedule.warning"):
            continue
        if name != "default":
            return False
        before, after = change["before"], change["after"]
        if address == "aws_cloudwatch_metric_alarm.schedule_errors":
            message = after.get("alarm_description")
            expected = {**before, "alarm_description": message}
        elif address == "aws_cloudwatch_event_target.spot_interruptions[0]":
            old, new = before.get("input_transformer") or [], after.get("input_transformer") or []
            if len(old) != 1 or len(new) != 1:
                return False
            message = new[0].get("input_template")
            expected = {**before, "input_transformer": [{**old[0], "input_template": message}]}
        else:
            return False
        if not message or "--name default" not in message or after != expected:
            return False
    return True


class FilterModule:
    def filters(self):
        return {
            "bench_minutes": bench_minutes,
            "bench_hours_argument": bench_hours_argument,
            "bench_session_in_minutes": bench_session_in_minutes,
            "bench_display_time": bench_display_time,
            "bench_display_time_left": bench_display_time_left,
            "bench_extension_allowed": bench_extension_allowed,
            "bench_schedule_error": bench_schedule_error,
        }
