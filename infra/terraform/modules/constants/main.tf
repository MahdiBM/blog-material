locals {
  project                 = "mahdibm-materials"
  aws_profile             = "mahdibm-materials"
  project_tag_key         = "Project"
  cost_allocation_tag_key = "mahdibm-materials-costs"
  session_name_tag_key    = "mahdibm-materials-session-costs"

  legacy_session = var.session_name == "default"

  cost_allocation_tag_values = {
    bootstrap = "bootstrap"
    session   = "session"
  }

  session_name_tags = {
    bootstrap = { (local.session_name_tag_key) = "bootstrap" }
    session   = local.legacy_session ? {} : { (local.session_name_tag_key) = var.session_name }
  }

  tags = {
    for stack, cost_allocation_tag_value in local.cost_allocation_tag_values :
    stack => merge({
      (local.project_tag_key)         = local.project
      ManagedBy                       = "terraform"
      source                          = "https://github.com/MahdiBM/blog-material"
      (local.cost_allocation_tag_key) = cost_allocation_tag_value
    }, local.session_name_tags[stack])
  }

  spot_interruption_rule_prefix = "${local.project}-spot-session-"
  schedule_errors_alarm_prefix  = "${local.project}-schedule-errors-"
  schedule_group_prefix         = "${local.project}-session-"

  legacy_spot_interruption_rule_name = "${local.project}-spot-interruptions"
  legacy_schedule_errors_alarm_name  = "${local.project}-schedule-errors"
  legacy_schedule_group_name         = local.project

  alerts_topic_name           = "${local.project}-alerts"
  spot_interruption_rule_name = local.legacy_session ? local.legacy_spot_interruption_rule_name : "${local.spot_interruption_rule_prefix}${var.session_name}"
  schedule_errors_alarm_name  = local.legacy_session ? local.legacy_schedule_errors_alarm_name : "${local.schedule_errors_alarm_prefix}${var.session_name}"
  budget_name                 = "${local.project}-monthly"
  scheduler_role_name         = "${local.project}-scheduler"
  schedule_group_name         = local.legacy_session ? local.legacy_schedule_group_name : "${local.schedule_group_prefix}${var.session_name}"
  key_pair_name               = local.legacy_session ? local.project : "${local.project}-${var.session_name}"
  security_group_name         = local.legacy_session ? "${local.project}-ssh" : "${local.project}-ssh-${var.session_name}"
  instance_name               = local.key_pair_name

  inventory_host_name  = "bench"
  inventory_group_name = "benchmark"

  ssh_user = "ubuntu"

  min_hours       = 0.33
  max_hours       = 30
  warning_minutes = 15
  markets         = ["spot", "on-demand"]
}
