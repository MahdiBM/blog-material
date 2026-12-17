resource "aws_cloudwatch_event_rule" "spot_interruptions" {
  count = var.market == "spot" ? 1 : 0

  name        = module.constants.spot_interruption_rule_name
  description = "Spot Instance interruption notices for the benchmark session"

  event_pattern = jsonencode({
    source        = ["aws.ec2"]
    "detail-type" = ["EC2 Spot Instance Interruption Warning"]
    detail = {
      "instance-id" = [aws_instance.bench.id]
    }
  })
}

locals {
  legacy_spot_interruption_template = <<-EOT
    "AWS is reclaiming Spot Instance <instance> (<action>)."
    "Copy results off the instance now, then run `make down`."
    "Region: <region>"
    "Time: <time>"
  EOT
}

resource "aws_cloudwatch_event_target" "spot_interruptions" {
  count = length(aws_cloudwatch_event_rule.spot_interruptions)

  rule = aws_cloudwatch_event_rule.spot_interruptions[count.index].name
  arn  = module.constants.alerts_topic_arn

  input_transformer {
    input_paths = {
      instance = "$.detail.instance-id"
      action   = "$.detail.instance-action"
      region   = "$.region"
      time     = "$.time"
    }

    input_template = local.legacy_session ? local.legacy_spot_interruption_template : <<-EOT
      "AWS is reclaiming Spot Instance <instance> (<action>) for session ${terraform.workspace}."
      "Run `${local.session_status}` and confirm the instance ID in this notice before acting."
      "Copy results off the instance now, then run `${local.session_down}`."
      "Region: <region>"
      "Time: <time>"
    EOT
  }
}

resource "aws_cloudwatch_metric_alarm" "schedule_errors" {
  alarm_name = module.constants.schedule_errors_alarm_name
  alarm_description = join(" ", local.legacy_session ? [
    "A schedule in the ${module.constants.schedule_group_name} group failed: the terminate call at the deadline or the ${module.constants.warning_minutes}-minute warning.",
    "Run `make status` to check the instance and `make down` to clean up the session.",
    ] : [
    "A schedule for session ${terraform.workspace}, instance ${aws_instance.bench.id}, failed: the terminate call at the deadline or the ${module.constants.warning_minutes}-minute warning.",
    "Run `${local.session_status}` and confirm the instance ID in this notice before running `${local.session_down}`.",
  ])
  namespace           = "AWS/Scheduler"
  metric_name         = "TargetErrorCount"
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [module.constants.alerts_topic_arn]

  dimensions = {
    ScheduleGroup = local.schedule_group_name
  }
}
