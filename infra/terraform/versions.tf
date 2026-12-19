terraform {
  required_version = "1.17.3"

  required_providers {
    ansible = {
      source  = "ansible/ansible"
      version = "1.5.2"
    }
    aws = {
      source  = "hashicorp/aws"
      version = "6.75.0"
    }
    time = {
      source  = "hashicorp/time"
      version = "0.14.2"
    }
  }
}

provider "aws" {
  profile             = module.constants.aws_profile
  region              = var.region
  allowed_account_ids = [var.account_id]
  max_retries         = var.launch_max_retries

  default_tags {
    tags = module.constants.tags.session
  }
}
