data "aws_caller_identity" "current" {}

data "aws_region" "current" {}

module "constants" {
  source = "../modules/constants"

  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region
}
