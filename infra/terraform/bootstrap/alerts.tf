resource "aws_sns_topic" "alerts" {
  name = module.constants.alerts_topic_name
}

data "aws_iam_policy_document" "alerts" {
  policy_id = try(jsondecode(file("${path.module}/../../config.json")).bootstrap.policy_id, null)

  statement {
    sid = "AccountOwner"
    actions = [
      "SNS:GetTopicAttributes",
      "SNS:SetTopicAttributes",
      "SNS:AddPermission",
      "SNS:RemovePermission",
      "SNS:DeleteTopic",
      "SNS:Subscribe",
      "SNS:ListSubscriptionsByTopic",
      "SNS:Publish",
    ]
    resources = [aws_sns_topic.alerts.arn]

    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${local.account_id}:root"]
    }
  }

  statement {
    sid       = "SpotInterruptions"
    actions   = ["SNS:Publish"]
    resources = [aws_sns_topic.alerts.arn]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = module.constants.spot_interruption_rule_source_arns
    }
  }

  statement {
    sid       = "CloudWatchAlarms"
    actions   = ["SNS:Publish"]
    resources = [aws_sns_topic.alerts.arn]

    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = module.constants.schedule_errors_alarm_source_arns
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_sns_topic_policy" "alerts" {
  arn    = aws_sns_topic.alerts.arn
  policy = data.aws_iam_policy_document.alerts.json

  depends_on = [
    aws_budgets_budget.monthly,
    aws_ce_cost_allocation_tag.session_name,
    aws_iam_role_policy.scheduler,
    aws_sns_topic_subscription.alerts_email,
  ]
}

resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alerts_email
}

resource "aws_ce_cost_allocation_tag" "bench" {
  tag_key = module.constants.cost_allocation_tag_key
  status  = "Active"
}

resource "aws_ce_cost_allocation_tag" "session_name" {
  tag_key = module.constants.session_name_tag_key
  status  = "Active"

  depends_on = [aws_sns_topic.alerts]
}

resource "aws_budgets_budget" "monthly" {
  name         = module.constants.budget_name
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name = "TagKeyValue"
    values = [
      for cost_allocation_tag_value in values(module.constants.cost_allocation_tag_values) :
      format("user:%s$%s", module.constants.cost_allocation_tag_key, cost_allocation_tag_value)
    ]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alerts_email]
  }

  dynamic "notification" {
    for_each = setsubtract(var.additional_budget_alerts_usd, [var.monthly_budget_usd])

    content {
      comparison_operator        = "GREATER_THAN"
      threshold                  = notification.value
      threshold_type             = "ABSOLUTE_VALUE"
      notification_type          = "ACTUAL"
      subscriber_email_addresses = [var.alerts_email]
    }
  }

  depends_on = [aws_ce_cost_allocation_tag.bench]
}
