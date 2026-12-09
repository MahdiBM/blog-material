terraform {
  required_version = "1.17.2"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "6.74.0"
    }
  }
}

provider "aws" {
  profile = module.constants.aws_profile

  default_tags {
    tags = module.constants.tags.bootstrap
  }
}
