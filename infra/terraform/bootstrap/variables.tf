variable "alerts_email" {
  type      = string
  sensitive = true

  validation {
    condition     = can(regex("^[^@\\s]+@[^@\\s]+$", var.alerts_email))
    error_message = "alerts_email must contain exactly one @ and no whitespace."
  }
}

variable "monthly_budget_usd" {
  type = number

  validation {
    condition     = var.monthly_budget_usd > 0
    error_message = "monthly_budget_usd must be greater than 0."
  }
}

variable "additional_budget_alerts_usd" {
  type     = set(number)
  default  = []
  nullable = false

  validation {
    condition     = length(setunion(var.additional_budget_alerts_usd, [var.monthly_budget_usd])) <= 10
    error_message = "Only 9 additional budget alerts are allowed. AWS allows up to 10, and 1 is reserved for the exact monthly_budget_usd amount."
  }

  validation {
    condition = alltrue([
      for amount in var.additional_budget_alerts_usd : try(amount >= 0 && amount <= 15000000000000, false)
    ])
    error_message = "Each amount in additional_budget_alerts_usd must be between $0 and $15,000,000,000,000."
  }
}
