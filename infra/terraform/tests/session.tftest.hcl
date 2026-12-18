mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-2" }
  }
  mock_data "aws_ec2_instance_type" {
    defaults = { supported_architectures = ["arm64"] }
  }
  mock_data "aws_ec2_instance_type_offerings" {
    defaults = { locations = ["us-east-2b"] }
  }
  mock_data "aws_subnets" {
    defaults = { ids = ["subnet-mock"] }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { insecure_value = "ami-1234567890abcdef0" }
  }
  mock_resource "aws_instance" {
    override_during = plan
    defaults = {
      id                                   = "i-00000000000000000"
      instance_initiated_shutdown_behavior = "provider-default"
    }
  }
}
mock_provider "ansible" {}
mock_provider "time" {
  override_during = plan
  mock_resource "time_offset" {
    defaults = {
      id           = "2030-01-01T00:00:00Z"
      unix         = 1893459600
      rfc3339      = "2030-01-01T01:00:00Z"
      base_rfc3339 = "2030-01-01T00:00:00Z"
    }
  }
}
variables {
  account_id            = "123456789012"
  region                = "us-east-2"
  instance_type         = "c9gd.medium"
  hours                 = 1
  availability_zone     = "us-east-2b"
  hourly_price_usd      = "1"
  alert_cost_summary    = "Estimated $0.1000, maximum $1.0000"
  ssh_self_ip           = true
  ssh_cidrs             = ["192.0.2.1/32"]
  ssh_client_public_key = "ssh-ed25519 offline-placeholder"
  ssh_host_public_key   = "ssh-ed25519 offline-placeholder"
  ssh_host_private_key  = "BEGIN OPENSSH PRIVATE KEY offline-placeholder"
}
run "spot" {
  command = plan
  variables {
    market = "spot"
    additional_prices = {
      disk_hourly_usd = "0.002150537634408602150537634409"
      ipv4_hourly_usd = "0.005"
    }
  }
  assert {
    condition = (
      aws_instance.bench.root_block_device[0].volume_size == 20 &&
      output.root_volume_size_gib == 20 &&
      output.additional_prices.disk_hourly_usd == "0.002150537634408602150537634409" &&
      output.additional_prices.gp3_monthly_usd_per_gib == null &&
      output.additional_prices.ipv4_hourly_usd == "0.005"
    )
    error_message = "Sessions without an explicit disk size must use 20 GiB and retain the hourly prices."
  }
  assert {
    condition     = strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "Spot Instance ${aws_instance.bench.id}")
    error_message = "The deadline warning must identify the Spot Instance."
  }
  assert {
    condition     = aws_instance.bench.instance_initiated_shutdown_behavior == "provider-default"
    error_message = "EC2 should control shutdown behavior for Spot Instances."
  }
  assert {
    condition     = aws_instance.bench.instance_market_options[0].spot_options[0].spot_instance_type == "one-time" && aws_instance.bench.instance_market_options[0].spot_options[0].instance_interruption_behavior == "terminate"
    error_message = "Spot Instances should terminate on interruption."
  }
  assert {
    condition     = jsondecode(aws_scheduler_schedule.terminate.target[0].input) == { InstanceIds = [aws_instance.bench.id] }
    error_message = "The deadline schedule must target this instance."
  }
  assert {
    condition = (
      aws_scheduler_schedule.terminate.schedule_expression == "at(2030-01-01T01:00:00)" &&
      aws_scheduler_schedule.warning.schedule_expression == "at(2030-01-01T00:45:00)" &&
      strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, var.alert_cost_summary) &&
      strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "make extend ARGS='--name ${terraform.workspace} --additional-hours 1'") &&
      strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "make down ARGS='--name ${terraform.workspace}'")
    )
    error_message = "The 15-minute warning must include the estimate and explain how to extend or end the session."
  }
  assert {
    condition = (
      jsondecode(aws_cloudwatch_event_rule.spot_interruptions[0].event_pattern).detail["instance-id"] == [aws_instance.bench.id] &&
      aws_cloudwatch_metric_alarm.schedule_errors.dimensions["ScheduleGroup"] == module.constants.schedule_group_name
    )
    error_message = "Spot Instance interruption notices and schedule errors must be scoped to the benchmark session."
  }
  assert {
    condition = (
      output.session_name == terraform.workspace &&
      module.constants.tags.session.Project == "mahdibm-materials" &&
      module.constants.tags.session["mahdibm-materials-costs"] == "session" &&
      aws_scheduler_schedule.terminate.group_name == aws_scheduler_schedule.warning.group_name &&
      aws_scheduler_schedule.terminate.group_name == aws_cloudwatch_metric_alarm.schedule_errors.dimensions.ScheduleGroup
    )
    error_message = "The workspace must identify the session, and both schedules and the alarm must use the same group."
  }
  assert {
    condition = terraform.workspace == "default" ? (
      length(aws_scheduler_schedule_group.session) == 0 &&
      aws_scheduler_schedule.terminate.group_name == "mahdibm-materials" &&
      aws_cloudwatch_event_rule.spot_interruptions[0].name == "mahdibm-materials-spot-interruptions" &&
      aws_cloudwatch_metric_alarm.schedule_errors.alarm_name == "mahdibm-materials-schedule-errors" &&
      aws_key_pair.session.key_name == "mahdibm-materials" &&
      aws_security_group.ssh.name == "mahdibm-materials-ssh" &&
      aws_instance.bench.tags.Name == "mahdibm-materials" &&
      !contains(keys(module.constants.tags.session), "mahdibm-materials-session-costs")
      ) : (
      one(aws_scheduler_schedule_group.session).name == "mahdibm-materials-session-${terraform.workspace}" &&
      aws_scheduler_schedule.terminate.group_name == one(aws_scheduler_schedule_group.session).name &&
      aws_cloudwatch_event_rule.spot_interruptions[0].name == "mahdibm-materials-spot-session-${terraform.workspace}" &&
      aws_cloudwatch_metric_alarm.schedule_errors.alarm_name == "mahdibm-materials-schedule-errors-${terraform.workspace}" &&
      aws_key_pair.session.key_name == "mahdibm-materials-${terraform.workspace}" &&
      aws_security_group.ssh.name == "mahdibm-materials-ssh-${terraform.workspace}" &&
      aws_instance.bench.tags.Name == "mahdibm-materials-${terraform.workspace}" &&
      module.constants.tags.session["mahdibm-materials-session-costs"] == terraform.workspace
    )
    error_message = "Named sessions must have independent resource names and tags. The legacy session must retain its original names and tags."
  }
  assert {
    condition = (
      alltrue([
        for message in [
          jsondecode(aws_scheduler_schedule.warning.target[0].input).Message,
          aws_cloudwatch_metric_alarm.schedule_errors.alarm_description,
          one(aws_cloudwatch_event_target.spot_interruptions[0].input_transformer).input_template,
        ] : strcontains(message, "make down ARGS='--name ${terraform.workspace}'") && strcontains(message, "confirm the instance ID in this notice")
      ]) &&
      strcontains(aws_cloudwatch_metric_alarm.schedule_errors.alarm_description, aws_instance.bench.id) &&
      strcontains(one(aws_cloudwatch_event_target.spot_interruptions[0].input_transformer).input_template, "<instance>")
    )
    error_message = "Every alert must identify the session, include its name in commands and ask the operator to verify the instance ID."
  }
}
run "on_demand" {
  command = plan
  variables {
    market               = "on-demand"
    root_volume_size_gib = 32
    additional_prices = {
      gp3_monthly_usd_per_gib = "0.08"
      ipv4_hourly_usd         = "0.005"
    }
  }
  assert {
    condition     = aws_instance.bench.root_block_device[0].volume_size == 32 && output.root_volume_size_gib == 32
    error_message = "The root disk must use the size saved for the session."
  }
  assert {
    condition = (
      output.additional_prices.disk_hourly_usd == null &&
      output.additional_prices.gp3_monthly_usd_per_gib == "0.08" &&
      output.additional_prices.ipv4_hourly_usd == "0.005"
    )
    error_message = "New sessions must retain the monthly gp3 rate and hourly IPv4 price."
  }
  assert {
    condition     = strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "On-Demand Instance ${aws_instance.bench.id}")
    error_message = "The deadline warning must identify the On-Demand Instance."
  }
  assert {
    condition     = aws_instance.bench.instance_initiated_shutdown_behavior == "terminate" && length(aws_instance.bench.instance_market_options) == 0
    error_message = "On-Demand Instances should terminate at shutdown without Spot Instance options."
  }
  assert {
    condition     = length(aws_cloudwatch_event_rule.spot_interruptions) == 0
    error_message = "On-Demand Instances should have no Spot Instance interruption rule."
  }
}
run "partial_additional_prices" {
  command = plan
  variables {
    market = "on-demand"
    additional_prices = {
      gp3_monthly_usd_per_gib = "0.08"
    }
  }
  assert {
    condition = (
      output.additional_prices.disk_hourly_usd == null &&
      output.additional_prices.gp3_monthly_usd_per_gib == "0.08" &&
      output.additional_prices.ipv4_hourly_usd == null
    )
    error_message = "The gp3 rate must be retained when the IPv4 price is missing."
  }
}
run "root_disk_too_small" {
  command = plan
  variables {
    market               = "on-demand"
    root_volume_size_gib = 7
  }
  expect_failures = [var.root_volume_size_gib]
}
run "root_disk_too_large" {
  command = plan
  variables {
    market               = "on-demand"
    root_volume_size_gib = 65537
  }
  expect_failures = [var.root_volume_size_gib]
}
run "root_disk_fractional" {
  command = plan
  variables {
    market               = "on-demand"
    root_volume_size_gib = 20.5
  }
  expect_failures = [var.root_volume_size_gib]
}
run "launch_legacy_disk" {
  command   = apply
  state_key = "legacy_disk"
  override_resource {
    target          = aws_instance.bench
    override_during = apply
  }
  variables {
    market               = "on-demand"
    root_volume_size_gib = 30
  }
  assert {
    condition     = output.root_volume_size_gib == 30 && output.additional_prices == null
    error_message = "The legacy session must have a 30 GiB root disk and no recorded additional prices."
  }
}
run "extend_legacy_disk" {
  command   = plan
  state_key = "legacy_disk"
  variables {
    market    = "on-demand"
    hours     = 2
    ssh_cidrs = ["192.0.2.2/32"]
  }
  assert {
    condition     = aws_instance.bench.root_block_device[0].volume_size == 30 && output.root_volume_size_gib == 30
    error_message = "Extending a session or updating SSH access must preserve its existing root volume size."
  }
}
