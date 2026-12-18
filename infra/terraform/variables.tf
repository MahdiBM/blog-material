variable "account_id" {
  type = string
}

variable "region" {
  type = string
}

variable "launch_max_retries" {
  type    = number
  default = null
}

variable "instance_type" {
  type = string

  validation {
    condition     = can(regex("^[a-z0-9-]+\\.[a-z0-9-]+$", var.instance_type))
    error_message = "instance_type must look like family.size, for example c7i.metal-24xl."
  }
}

variable "root_volume_size_gib" {
  type     = number
  default  = 20
  nullable = false

  validation {
    condition     = var.root_volume_size_gib == floor(var.root_volume_size_gib) && var.root_volume_size_gib >= 8 && var.root_volume_size_gib <= 65536
    error_message = "root_volume_size_gib must be a whole number from 8 to 65536."
  }
}

variable "hours" {
  type = number

  validation {
    condition     = var.hours == floor(var.hours) && var.hours >= 1
    error_message = "hours must be a whole number of at least 1."
  }
}

variable "market" {
  type = string

  validation {
    condition     = contains(module.constants.markets, var.market)
    error_message = "market must be one of ${join(", ", module.constants.markets)}."
  }
}

variable "availability_zone" {
  type    = string
  default = null
}

variable "hourly_price_usd" {
  type = string

  validation {
    condition     = can(regex("^[0-9]+(\\.[0-9]+)?$", var.hourly_price_usd))
    error_message = "hourly_price_usd must be a plain decimal number, for example 1.234."
  }
}

variable "additional_prices" {
  type = object({
    disk_hourly_usd         = optional(string)
    gp3_monthly_usd_per_gib = optional(string)
    ipv4_hourly_usd         = optional(string)
  })
  default = null
}

variable "alert_cost_summary" {
  type    = string
  default = null
}

variable "ssh_self_ip" {
  type = bool
}

variable "ssh_cidrs" {
  type      = list(string)
  sensitive = true
  nullable  = false

  validation {
    condition = alltrue([
      for cidr in var.ssh_cidrs :
      try(cidr == "${cidrhost(cidr, 0)}/${tonumber(split("/", cidr)[1])}", false)
    ])
    error_message = "--ssh-ip must contain IPv4 or IPv6 CIDRs written as network addresses, for example 192.0.2.0/24."
  }

  validation {
    condition = anytrue([for cidr in var.ssh_cidrs : can(cidrnetmask(cidr))]) && (
      !var.ssh_self_ip || try(endswith(one(var.ssh_cidrs), "/32"), false)
    )
    error_message = "--ssh-ip must include an IPv4 range. The self-ip lookup must return one IPv4 address."
  }
}

variable "ssh_client_public_key" {
  type = string

  validation {
    condition     = startswith(var.ssh_client_public_key, "ssh-ed25519 ")
    error_message = "ssh_client_public_key must be an ssh-ed25519 public key."
  }
}

variable "ssh_host_public_key" {
  type = string

  validation {
    condition     = startswith(var.ssh_host_public_key, "ssh-ed25519 ")
    error_message = "ssh_host_public_key must be an ssh-ed25519 public key."
  }
}

variable "ssh_host_private_key" {
  type      = string
  sensitive = true

  validation {
    condition     = strcontains(var.ssh_host_private_key, "BEGIN OPENSSH PRIVATE KEY")
    error_message = "ssh_host_private_key must be an OpenSSH private key."
  }
}
