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

variable "tag_source" {
  type        = bool
  default     = true
  description = "Keep the original tag set when extending or updating SSH on sessions created before the source tag."
}

variable "image" {
  type = object({
    id              = string
    source_id       = string
    mode            = string
    swift_version   = string
    swiftly_version = string
    swiftly_sha256  = optional(string)
    build_id        = optional(string)
  })
  default = null

  validation {
    condition = var.image == null ? true : alltrue([
      for id in [var.image.id, var.image.source_id] : can(regex("^ami-([0-9a-f]{8}|[0-9a-f]{17})$", id))
    ])
    error_message = "The image ID and source ID must be EC2 AMI IDs."
  }

  validation {
    condition = var.image == null ? true : (
      var.image.mode == "builder" ? try(length(trimspace(var.image.build_id)) > 0, false) : var.image.build_id == null
    )
    error_message = "Supply a build ID only for a builder."
  }

  validation {
    condition = var.image == null ? true : alltrue([
      for version in [var.image.swift_version, var.image.swiftly_version] : can(regex("^[0-9]+\\.[0-9]+\\.[0-9]+$", version))
    ])
    error_message = "The Swift and Swiftly pins must be exact versions such as 6.4.4 or 1.2.0."
  }

  validation {
    condition     = try(var.image.swiftly_sha256, null) == null || can(regex("^[0-9a-f]{64}$", var.image.swiftly_sha256))
    error_message = "The Swiftly SHA-256 checksum must contain 64 lowercase hexadecimal characters."
  }
}

variable "instance_type" {
  type = string

  validation {
    condition     = can(regex("^[a-z0-9-]+\\.[a-z0-9-]+$", var.instance_type))
    error_message = "instance_type must look like family.size, for example c7i.metal-24xl."
  }

  validation {
    condition     = !startswith(var.instance_type, "mac")
    error_message = "EC2 Mac instances are unsupported. They require a Dedicated Host for at least 24 hours, which makes them a poor fit for short benchmarks."
  }
}

variable "root_volume_size_gib" {
  type     = number
  default  = 20
  nullable = false

  validation {
    condition     = var.root_volume_size_gib == floor(var.root_volume_size_gib) && var.root_volume_size_gib <= 65536
    error_message = "root_volume_size_gib must be a whole number no greater than 65536."
  }
}

variable "hours" {
  type        = number
  default     = null
  description = "Lifetime in older saved session files."
}

variable "minutes" {
  type    = number
  default = null

  validation {
    condition = var.minutes == null ? try(var.hours >= module.constants.min_hours, false) : (
      var.hours == null && var.minutes == floor(var.minutes) && var.minutes >= ceil(module.constants.min_hours * 60)
    )
    error_message = "Supply a lifetime of at least ${ceil(module.constants.min_hours * 60)} minutes, in hours or whole minutes."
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
