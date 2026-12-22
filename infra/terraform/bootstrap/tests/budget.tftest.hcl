mock_provider "aws" {
  override_during = plan
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-2" }
  }
  mock_resource "aws_scheduler_schedule_group" {
    defaults = { arn = "arn:aws:scheduler:us-east-2:123456789012:schedule-group/mahdibm-materials" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-2:123456789012:mahdibm-materials-alerts" }
  }
}

variables {
  alerts_email                 = "alerts@example.com"
  monthly_budget_usd           = 10
  additional_budget_alerts_usd = []
}

run "monthly_budget_only" {
  command = plan
  variables { additional_budget_alerts_usd = null }

  assert {
    condition = (
      aws_budgets_budget.monthly.limit_amount == "10" &&
      one(aws_budgets_budget.monthly.notification).threshold_type == "PERCENTAGE" &&
      one(aws_budgets_budget.monthly.notification).threshold == 100
    )
    error_message = "Without additional amounts, the existing 100% budget alert must stay in place."
  }
}

run "additional_budget_alerts" {
  command = plan
  variables { additional_budget_alerts_usd = [0.5, 1, 2, 3, 4, 5, 6, 7, 7, 10, 15] }

  assert {
    condition = (
      length(aws_budgets_budget.monthly.notification) == 10 &&
      toset([
        for alert in aws_budgets_budget.monthly.notification :
        alert.threshold if alert.threshold_type == "ABSOLUTE_VALUE"
      ]) == toset([0.5, 1, 2, 3, 4, 5, 6, 7, 15]) &&
      one([
        for alert in aws_budgets_budget.monthly.notification :
        alert.threshold if alert.threshold_type == "PERCENTAGE"
      ]) == 100
    )
    error_message = "Keep the budget alert and send one additional alert per distinct dollar amount."
  }
  assert {
    condition = (
      one(aws_budgets_budget.monthly.cost_filter).name == "TagKeyValue" &&
      toset(one(aws_budgets_budget.monthly.cost_filter).values) == toset([
        "user:mahdibm-materials-costs$bootstrap",
        "user:mahdibm-materials-costs$session",
      ])
    )
    error_message = "Only tagged bootstrap and session costs should count toward the budget."
  }
  assert {
    condition = alltrue([
      for alert in aws_budgets_budget.monthly.notification :
      alert.notification_type == "ACTUAL" && alert.comparison_operator == "GREATER_THAN" &&
      alert.subscriber_email_addresses == toset([var.alerts_email])
    ])
    error_message = "Every alert must email the configured address when actual spending exceeds the threshold."
  }
}

run "too_many_budget_alerts" {
  command = plan
  variables { additional_budget_alerts_usd = [1, 2, 3, 4, 5, 6, 7, 8, 9, 11] }
  expect_failures = [var.additional_budget_alerts_usd]
}

run "negative_budget_alert" {
  command = plan
  variables { additional_budget_alerts_usd = [-1] }
  expect_failures = [var.additional_budget_alerts_usd]
}

run "bootstrap_version" {
  command = plan

  assert {
    condition = (
      data.aws_iam_policy_document.alerts.policy_id == jsondecode(file("${path.module}/../../config.json")).bootstrap.policy_id &&
      can(regex("^mahdibm-materials-bootstrap-v[1-9][0-9]*$", data.aws_iam_policy_document.alerts.policy_id))
    )
    error_message = "The SNS policy must record the bootstrap version required by the session commands."
  }
}

run "session_support" {
  command = plan

  assert {
    condition = (
      aws_scheduler_schedule_group.bench.name == "mahdibm-materials" &&
      module.constants.tags.bootstrap.source == "https://github.com/MahdiBM/blog-material" &&
      module.constants.tags.bootstrap["mahdibm-materials-session-costs"] == "bootstrap" &&
      aws_ce_cost_allocation_tag.session_name.tag_key == "mahdibm-materials-session-costs" &&
      aws_ce_cost_allocation_tag.session_name.status == "Active"
    )
    error_message = "Bootstrap must keep the legacy schedule group and activate the new cost allocation tag."
  }
  assert {
    condition = tomap({
      for condition in one(data.aws_iam_policy_document.scheduler_assume.statement).condition :
      "${condition.test}:${condition.variable}" => toset(condition.values)
      }) == tomap({
      "StringEquals:aws:SourceAccount" = toset(["123456789012"])
      "ArnLike:aws:SourceArn" = toset([
        "arn:aws:scheduler:us-east-2:123456789012:schedule-group/mahdibm-materials",
        "arn:aws:scheduler:us-east-2:123456789012:schedule-group/mahdibm-materials-session-*",
      ])
    })
    error_message = "Only legacy and named project schedule groups in this account and region may assume the scheduler role."
  }
  assert {
    condition = one([
      for statement in data.aws_iam_policy_document.scheduler.statement :
      toset(statement.actions) == toset(["ec2:TerminateInstances"]) &&
      toset(statement.resources) == toset(["arn:aws:ec2:us-east-2:123456789012:instance/*"]) &&
      tomap({
        for condition in statement.condition :
        "${condition.test}:${condition.variable}" => toset(condition.values)
        }) == tomap({
        "StringEquals:aws:ResourceTag/Project"                 = toset(["mahdibm-materials"])
        "StringEquals:aws:ResourceTag/mahdibm-materials-costs" = toset(["session"])
      })
      if statement.sid == "TerminateBenchmarkInstances"
    ])
    error_message = "The scheduler must terminate only benchmark session instances in this account and region."
  }
  assert {
    condition = tomap({
      for statement in data.aws_iam_policy_document.alerts.statement :
      statement.sid => {
        actions   = toset(statement.actions)
        resources = toset(statement.resources)
        service   = toset(one(statement.principals).identifiers)
        scope = tomap({
          for condition in statement.condition :
          "${condition.test}:${condition.variable}" => toset(condition.values)
        })
      }
      if statement.sid != "AccountOwner"
      }) == tomap({
      SpotInterruptions = {
        actions   = toset(["SNS:Publish"])
        resources = toset([aws_sns_topic.alerts.arn])
        service   = toset(["events.amazonaws.com"])
        scope = tomap({
          "ArnLike:aws:SourceArn" = toset([
            "arn:aws:events:us-east-2:123456789012:rule/mahdibm-materials-spot-interruptions",
            "arn:aws:events:us-east-2:123456789012:rule/mahdibm-materials-spot-session-*",
          ])
        })
      }
      CloudWatchAlarms = {
        actions   = toset(["SNS:Publish"])
        resources = toset([aws_sns_topic.alerts.arn])
        service   = toset(["cloudwatch.amazonaws.com"])
        scope = tomap({
          "StringEquals:aws:SourceAccount" = toset(["123456789012"])
          "ArnLike:aws:SourceArn" = toset([
            "arn:aws:cloudwatch:us-east-2:123456789012:alarm:mahdibm-materials-schedule-errors",
            "arn:aws:cloudwatch:us-east-2:123456789012:alarm:mahdibm-materials-schedule-errors-*",
          ])
        })
      }
    })
    error_message = "The alerts topic must permit only the legacy alarm and rule and the named project alarms and rules in this account and region."
  }
}
