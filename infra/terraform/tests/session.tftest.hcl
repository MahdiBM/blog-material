mock_provider "aws" {
  override_during = plan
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
  variables { market = "spot" }
  assert {
    condition     = startswith(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "Spot Instance ${aws_instance.bench.id}")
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
    condition     = jsondecode(aws_scheduler_schedule.terminate.target[0].input).InstanceIds[0] == aws_instance.bench.id
    error_message = "The deadline schedule must target this instance."
  }
  assert {
    condition = (
      aws_scheduler_schedule.terminate.schedule_expression == "at(2030-01-01T01:00:00)" &&
      aws_scheduler_schedule.warning.schedule_expression == "at(2030-01-01T00:45:00)" &&
      strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, var.alert_cost_summary) &&
      strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "make extend ARGS='--additional-hours 1'") &&
      strcontains(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "make down")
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
}
run "on_demand" {
  command = plan
  variables { market = "on-demand" }
  assert {
    condition     = startswith(jsondecode(aws_scheduler_schedule.warning.target[0].input).Message, "On-Demand Instance ${aws_instance.bench.id}")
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
