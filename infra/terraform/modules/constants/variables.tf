variable "account_id" {
  type = string
}

variable "region" {
  type = string
}

variable "session_name" {
  type    = string
  default = "default"

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9.-]{0,30}[a-z0-9])?$", var.session_name)) && !strcontains(var.session_name, "..")
    error_message = "Session names must contain 1–32 lowercase letters, digits, dots, or hyphens, start and end with a letter or digit, and have no consecutive dots."
  }
}
