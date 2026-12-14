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
}

resource "aws_scheduler_schedule" "terminate" {
  name                = "terminate"
  group_name          = module.constants.schedule_group_name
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
  group_name          = module.constants.schedule_group_name
  schedule_expression = "at(${formatdate(local.schedule_time_format, local.warning_at)})"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:sns:publish"
    role_arn = module.constants.scheduler_role_arn

    input = jsonencode({
      TopicArn = module.constants.alerts_topic_arn
      Subject  = "mahdibm-materials bench: ${var.instance_type} terminates in ${module.constants.warning_minutes} minutes"
      Message = join("\n", compact([
        "${local.instance_summary} terminates at ${local.deadline}.",
        "Copy results off the instance now. To keep working for one more hour, run `make extend ARGS='--additional-hours 1'` before the deadline.",
        "Run `make down` when finished, even if the instance has already terminated.",
        var.alert_cost_summary,
      ]))
    })
  }
}
