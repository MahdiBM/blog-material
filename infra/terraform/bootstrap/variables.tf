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
