mock_provider "aws" {}

variables {
  alerts_email       = "alerts@example.com"
  monthly_budget_usd = 10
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
