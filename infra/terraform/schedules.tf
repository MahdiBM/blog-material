resource "time_offset" "deadline" {
  offset_hours = var.hours

  lifecycle {
    postcondition {
      condition     = var.hours <= module.constants.max_hours || timecmp(self.rfc3339, timeadd(plantimestamp(), "${module.constants.max_hours}h")) <= 0
      error_message = "The deadline ${self.rfc3339} is more than ${module.constants.max_hours} h from now."
    }
  }
}

locals {
  schedule_time_format = "YYYY-MM-DD'T'hh:mm:ss"
  instance_summary     = format("%s Instance %s (%s)", title(var.market), aws_instance.bench.id, var.instance_type)
  schedule_group_name  = local.legacy_session ? module.constants.schedule_group_name : aws_scheduler_schedule_group.session[0].name
}

resource "aws_scheduler_schedule_group" "session" {
  count = local.legacy_session ? 0 : 1

  name = module.constants.schedule_group_name
}

resource "aws_scheduler_schedule" "terminate" {
  name                = "terminate"
  group_name          = local.schedule_group_name
  schedule_expression = "at(${formatdate(local.schedule_time_format, local.deadline)})"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances"
    role_arn = module.constants.scheduler_role_arn

    input = jsonencode({
      InstanceIds = [aws_instance.bench.id]
    })
  }
}

resource "aws_scheduler_schedule" "warning" {
  name                = "warning"
  group_name          = local.schedule_group_name
  schedule_expression = "at(${formatdate(local.schedule_time_format, local.warning_at)})"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:sns:publish"
    role_arn = module.constants.scheduler_role_arn

    input = jsonencode({
      TopicArn = module.constants.alerts_topic_arn
      Subject  = local.legacy_session ? "mahdibm-materials bench: ${var.instance_type} terminates in ${module.constants.warning_minutes} minutes" : "Benchmark ${terraform.workspace} ends in ${module.constants.warning_minutes} minutes"
      Message = join("\n", compact(local.legacy_session ? [
        "${local.instance_summary} terminates at ${local.deadline}.",
        "Copy results off the instance now. To keep working for one more hour, run `make extend ARGS='--additional-hours 1'` before the deadline.",
        "Run `make down` when finished, even if the instance has already terminated.",
        var.alert_cost_summary,
        ] : [
        "Session ${terraform.workspace}: ${local.instance_summary} terminates at ${local.deadline}.",
        "Run `${local.session_status}` and confirm the instance ID in this notice before acting.",
        "Copy results off the instance now. To keep working for one more hour, run `${local.session_extend}` before the deadline.",
        "Run `${local.session_down}` when finished, even if the instance has already terminated.",
        var.alert_cost_summary,
      ]))
    })
  }
}
