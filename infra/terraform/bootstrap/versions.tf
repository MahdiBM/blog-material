terraform {
  required_version = "1.17.3"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "6.75.0"
    }
  }
}

provider "aws" {
  profile = module.constants.aws_profile

  default_tags {
    tags = module.constants.tags.bootstrap
  }
}
