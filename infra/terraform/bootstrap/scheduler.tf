resource "aws_scheduler_schedule_group" "bench" {
  name = module.constants.schedule_group_name
}

data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = [aws_scheduler_schedule_group.bench.arn, module.constants.named_schedule_group_source_arn]
    }
  }
}

resource "aws_iam_role" "scheduler" {
  name               = module.constants.scheduler_role_name
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "scheduler" {
  statement {
    sid       = "TerminateBenchmarkInstances"
    actions   = ["ec2:TerminateInstances"]
    resources = ["arn:aws:ec2:${local.region}:${local.account_id}:instance/*"]

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/${module.constants.project_tag_key}"
      values   = [module.constants.project]
    }

    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/${module.constants.cost_allocation_tag_key}"
      values   = [module.constants.cost_allocation_tag_values.session]
    }
  }

  statement {
    sid       = "PublishAlerts"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alerts.arn]
  }
}

resource "aws_iam_role_policy" "scheduler" {
  name   = module.constants.scheduler_role_name
  role   = aws_iam_role.scheduler.id
  policy = data.aws_iam_policy_document.scheduler.json
}
