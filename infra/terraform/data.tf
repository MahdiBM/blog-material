data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

module "constants" {
  source = "./modules/constants"

  account_id   = data.aws_caller_identity.current.account_id
  region       = data.aws_region.current.region
  session_name = terraform.workspace
}

data "aws_ec2_instance_type" "selected" {
  instance_type = var.instance_type
}

data "aws_ec2_instance_type_offerings" "selected" {
  location_type = "availability-zone"

  filter {
    name   = "instance-type"
    values = [var.instance_type]
  }
}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "selected" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "default-for-az"
    values = ["true"]
  }

  filter {
    name   = "state"
    values = ["available"]
  }

  filter {
    name   = "availability-zone"
    values = var.availability_zone == null ? data.aws_ec2_instance_type_offerings.selected.locations : [var.availability_zone]
  }

  lifecycle {
    precondition {
      condition     = length(data.aws_ec2_instance_type_offerings.selected.locations) > 0
      error_message = "${var.instance_type} is not offered in any availability zone of ${data.aws_region.current.region}."
    }

    precondition {
      condition     = var.availability_zone == null || contains(data.aws_ec2_instance_type_offerings.selected.locations, var.availability_zone)
      error_message = "${var.instance_type} is not offered in ${coalesce(var.availability_zone, data.aws_region.current.region)}."
    }

    postcondition {
      condition     = length(self.ids) > 0
      error_message = "The default VPC has no default subnet in an availability zone that offers ${var.instance_type}."
    }
  }
}

data "aws_ssm_parameter" "ubuntu_ami" {
  name = "/aws/service/canonical/ubuntu/server/${module.constants.ubuntu_release}/stable/current/${local.ami_architecture}/hvm/ebs-gp3/ami-id"
}

locals {
  legacy_session = terraform.workspace == "default"

  session_status = "make status ARGS='--name ${terraform.workspace}'"
  session_down   = "make down ARGS='--name ${terraform.workspace}'"
  session_extend = "make extend ARGS='--name ${terraform.workspace} --additional-hours 1'"

  supported_architectures = data.aws_ec2_instance_type.selected.supported_architectures

  ami_architecture = contains(local.supported_architectures, "arm64") ? "arm64" : "amd64"

  subnet_id = sort(data.aws_subnets.selected.ids)[0]

  deadline = time_offset.deadline.rfc3339

  deadline_calendar = formatdate("YYYY-MM-DD hh:mm:ss", local.deadline)

  warning_at = timeadd(local.deadline, "-${module.constants.warning_minutes}m")
}
