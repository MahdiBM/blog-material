locals {
  project                 = "mahdibm-materials"
  aws_profile             = "mahdibm-materials"
  project_tag_key         = "Project"
  cost_allocation_tag_key = "mahdibm-materials-costs"

  cost_allocation_tag_values = {
    bootstrap = "bootstrap"
    session   = "session"
  }

  tags = {
    for stack, cost_allocation_tag_value in local.cost_allocation_tag_values :
    stack => {
      (local.project_tag_key)         = local.project
      ManagedBy                       = "terraform"
      (local.cost_allocation_tag_key) = cost_allocation_tag_value
    }
  }

  alerts_topic_name           = "${local.project}-alerts"
  spot_interruption_rule_name = "${local.project}-spot-interruptions"
  schedule_errors_alarm_name  = "${local.project}-schedule-errors"
  budget_name                 = "${local.project}-monthly"
  scheduler_role_name         = "${local.project}-scheduler"
  schedule_group_name         = local.project
  key_pair_name               = local.project
  security_group_name         = "${local.project}-ssh"
  instance_name               = local.project

  inventory_host_name  = "bench"
  inventory_group_name = "benchmark"

  ssh_user             = "ubuntu"
  ubuntu_release       = "26.04"
  root_volume_size_gib = 30

  max_hours       = 12
  warning_minutes = 15
  markets         = ["spot", "on-demand"]
}
