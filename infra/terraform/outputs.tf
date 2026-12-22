output "instance_id" {
  value = aws_instance.bench.id
}

output "image" {
  value = merge(var.image, { id = aws_instance.bench.ami })
}

output "session_name" {
  value = terraform.workspace
}

output "source" {
  value = lookup(local.session_tags, "source", null)
}

output "instance_type" {
  value = var.instance_type
}

output "public_ip" {
  value = aws_instance.bench.public_ip
}

output "account_id" {
  value = data.aws_caller_identity.current.account_id
}

output "region" {
  value = data.aws_region.current.region
}

output "availability_zone" {
  value = aws_instance.bench.availability_zone
}

output "minutes" {
  value = local.session_minutes
}

output "hourly_price_usd" {
  value = var.hourly_price_usd
}

output "root_volume_size_gib" {
  value = aws_instance.bench.root_block_device[0].volume_size
}

output "additional_prices" {
  value = var.additional_prices
}

output "alert_cost_summary" {
  value = var.alert_cost_summary
}

output "market" {
  value = var.market
}

output "deadline" {
  value = local.deadline
}

output "deadline_unix" {
  value = time_offset.deadline.unix
}

output "deadline_calendar" {
  value = local.deadline_calendar
}

output "ssh_user" {
  value = module.constants.ssh_user
}

output "ssh_ip" {
  value = join(",", local.ssh_sources)
}
