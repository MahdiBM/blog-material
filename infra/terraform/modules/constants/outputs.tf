output "project" {
  value = local.project
}

output "aws_profile" {
  value = local.aws_profile
}

output "tags" {
  value = local.tags
}

output "project_tag_key" {
  value = local.project_tag_key
}

output "cost_allocation_tag_key" {
  value = local.cost_allocation_tag_key
}

output "session_name_tag_key" {
  value = local.session_name_tag_key
}

output "cost_allocation_tag_values" {
  value = local.cost_allocation_tag_values
}

output "alerts_topic_name" {
  value = local.alerts_topic_name
}

output "spot_interruption_rule_name" {
  value = local.spot_interruption_rule_name
}

output "schedule_errors_alarm_name" {
  value = local.schedule_errors_alarm_name
}

output "schedule_errors_alarm_source_arns" {
  value = [
    "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:${local.legacy_schedule_errors_alarm_name}",
    "arn:aws:cloudwatch:${var.region}:${var.account_id}:alarm:${local.schedule_errors_alarm_prefix}*",
  ]
}

output "budget_name" {
  value = local.budget_name
}

output "scheduler_role_name" {
  value = local.scheduler_role_name
}

output "schedule_group_name" {
  value = local.schedule_group_name
}

output "key_pair_name" {
  value = local.key_pair_name
}

output "security_group_name" {
  value = local.security_group_name
}

output "instance_name" {
  value = local.instance_name
}

output "inventory_host_name" {
  value = local.inventory_host_name
}

output "inventory_group_name" {
  value = local.inventory_group_name
}

output "ssh_user" {
  value = local.ssh_user
}

output "ubuntu_release" {
  value = local.ubuntu_release
}

output "root_volume_size_gib" {
  value = local.root_volume_size_gib
}

output "max_hours" {
  value = local.max_hours
}

output "warning_minutes" {
  value = local.warning_minutes
}

output "markets" {
  value = local.markets
}

output "alerts_topic_arn" {
  value = "arn:aws:sns:${var.region}:${var.account_id}:${local.alerts_topic_name}"
}

output "spot_interruption_rule_source_arns" {
  value = [
    "arn:aws:events:${var.region}:${var.account_id}:rule/${local.legacy_spot_interruption_rule_name}",
    "arn:aws:events:${var.region}:${var.account_id}:rule/${local.spot_interruption_rule_prefix}*",
  ]
}

output "scheduler_role_arn" {
  value = "arn:aws:iam::${var.account_id}:role/${local.scheduler_role_name}"
}

output "named_schedule_group_source_arn" {
  value = "arn:aws:scheduler:${var.region}:${var.account_id}:schedule-group/${local.schedule_group_prefix}*"
}
