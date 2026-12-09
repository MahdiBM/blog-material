import json
from datetime import UTC, datetime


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


def bench_schedule_error(raw, session, project, pending_hours=0):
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
    if not isinstance(payload, dict) or payload.get("InstanceIds") != [session["instance_id"]]:
        return f"The termination schedule must target only {session['instance_id']}."

    deadline = datetime.fromtimestamp(int(session["deadline_unix"]), UTC)
    expected = {f"at({deadline:%Y-%m-%dT%H:%M:%S})"}
    if pending_hours:
        previous = datetime.fromtimestamp(int(session["deadline_unix"]) - int(pending_hours) * 3600, UTC)
        expected.add(f"at({previous:%Y-%m-%dT%H:%M:%S})")

    when = schedule.get("ScheduleExpression")
    zone = schedule.get("ScheduleExpressionTimezone", "UTC")
    if not isinstance(when, str) or when not in expected or zone != "UTC":
        return f"AWS reports {when} {zone}. Expected termination at {deadline:%Y-%m-%d %H:%M:%S} UTC."
    return ""


class FilterModule:
    def filters(self):
        return {
            "bench_display_time": bench_display_time,
            "bench_display_time_left": bench_display_time_left,
            "bench_schedule_error": bench_schedule_error,
        }
