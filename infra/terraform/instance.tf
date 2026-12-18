resource "aws_key_pair" "session" {
  key_name   = module.constants.key_pair_name
  public_key = var.ssh_client_public_key
}

resource "aws_security_group" "ssh" {
  name        = module.constants.security_group_name
  description = "SSH to the mahdibm-materials benchmark instance"
  vpc_id      = data.aws_vpc.default.id
}

locals {
  ssh_sources = var.ssh_self_ip ? ["self-ip"] : nonsensitive(var.ssh_cidrs)
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  for_each = toset(local.ssh_sources)

  security_group_id = aws_security_group.ssh.id
  description       = "SSH, key only"
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
  cidr_ipv4         = strcontains(each.key, ":") ? null : (var.ssh_self_ip ? one(var.ssh_cidrs) : each.key)
  cidr_ipv6         = strcontains(each.key, ":") ? each.key : null
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.ssh.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_instance" "bench" {
  ami                                  = data.aws_ssm_parameter.ubuntu_ami.insecure_value
  instance_type                        = var.instance_type
  subnet_id                            = local.subnet_id
  vpc_security_group_ids               = [aws_security_group.ssh.id]
  key_name                             = aws_key_pair.session.key_name
  associate_public_ip_address          = true
  instance_initiated_shutdown_behavior = var.market == "on-demand" ? "terminate" : null

  user_data = templatefile("${path.module}/cloud-init.yaml.tftpl", {
    ssh_host_private_key = var.ssh_host_private_key
    ssh_host_public_key  = var.ssh_host_public_key
    deadline_calendar    = local.deadline_calendar
  })

  dynamic "instance_market_options" {
    for_each = var.market == "spot" ? [var.market] : []

    content {
      market_type = instance_market_options.value

      spot_options {
        spot_instance_type             = "one-time"
        instance_interruption_behavior = "terminate"
      }
    }
  }

  metadata_options {
    http_endpoint = "enabled"
    http_tokens   = "required"
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.root_volume_size_gib
    encrypted             = true
    delete_on_termination = true
  }

  tags = {
    Name = module.constants.instance_name
  }

  lifecycle {
    ignore_changes = [ami, user_data, root_block_device[0].volume_size]

    precondition {
      condition     = !strcontains(terraform.workspace, ".-") && !strcontains(terraform.workspace, "-.")
      error_message = "The session name is the instance hostname. A hyphen cannot go immediately before or after a dot."
    }

    precondition {
      condition     = contains(local.supported_architectures, "x86_64") || contains(local.supported_architectures, "arm64")
      error_message = "${var.instance_type} supports neither x86_64 nor arm64, which the Ubuntu AMIs require."
    }
  }
}
