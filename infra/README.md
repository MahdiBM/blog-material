# Infra

Infrastructure setup, primarily to manually run the benchmarks of the repo on disposable ephemeral EC2 instances.

- The resources will be created in your own AWS account via Terraform and Ansible.
- You'll be accordingly billed real money by AWS. See [Costs Overview](#costs-overview) for full info.
  - I take no explicit or implicit responsibility for any of the setup or the costs or consequences of using the setup. Use at your own risk.
  - However, this is what I use myself. The rest of this file tries to mention what will cost you and what will not.
- The complete setup code is what you see in this folder.
- I earn nothing from you using this setup.
  - There is no setup for any kind of telemetry or any other nonsense sent to me or such.

## Requirements

- `mise` ([install](https://mise.jdx.dev/installing-mise.html)).
- An AWS account.
  - You have to choose a region for the infra as well which affects instance availability and pricing.
  - We'll use `us-east-2` in the examples, but there is no silver bullet.

## TL;DR

Read the sections below for more accurate info, but in short, it'll go like this for most people:
- You ensure you have the [Requirements](#requirements).
- You run [Installation](#installation), confirm a few things, and wait ~45 minutes to finish.
  - This adds a constant monthly cost of ~$1 to your account.
  - [Uninstallation](#uninstallation) option is also supported.
- You then have to wait for AWS to accept quota increase and turn on your allocation tags.
- After the wait is done, you run benchmark instances, ssh into them, then down them.
  - Via commands like `make up ARGS='--name instance-c9gd --type c9gd.medium --hours 0.5'`.
  - You can use commands like `make list-machines ARGS='--min-gen 8 --pmu'` to choose your machines.
  - You'll be paying for them accordingly (costs are mentioned in the commands).
    - Typically you'll only be paying for the "Spot" price of instances which is a few times lower than usual.

## You Don't Need This, But Might In The Future?

There are 2 primary things that are AWS-dependent and can take from few hours to 2-3 days.   

If you want to do the full setup right now, you should skip to the next section instead.

If you currently don't need this setup but might come to need it in the future, it's recommended to get those things out of the way right now so in the future you don't need to wait on AWS responses.   
There are only a couple of them. They are easy to get done and AWS won't bill you for them.

For more info, run these commands from repository root:

```bash
# install the pinned tools
make install
# login to AWS
# first use will ask for a region. You can enter a region like "us-east-2"
make aws ARGS='login'
# prepare for a future bootstrap
make prepare-for-bootstrap
```

My personal experience was that cost allocation tag activation took ~5 hours and quota increases took until next day evening.

## Installation

Run from the repository root; see Requirements above.   
You'll might need to wait hours for AWS to accept your requests (see below).

```bash
# install the pinned tools
make install
# login to AWS
# first use will ask for a region. You can enter a region like "us-east-2"
make aws ARGS='login'
```

> [!NOTE]
> We'll assume you use `make aws ARGS='login'`, but if you use SSO (typically in a corporate environment),
> run `make aws ARGS='configure sso'` instead.   
> Later, sign in with `make aws ARGS='sso login'` ([AWS CLI docs](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sso.html)).

Edit `infra/config.local.json` and set `bootstrap.alerts_email` to a reachable address (required).   
It's recommended to review the rest of the options as well, but no other field is required to modify.
Then:

```bash
# run bootstrap
make bootstrap
```

- Expect ~$0.015 or so of costs to build both [preconfigured images](#preconfigured-images) and ~$1/month or so to store them.
  - Also expect ~22 minutes of run-time when it's rebuilding both images (e.g. in the first run).
- Confirm the SNS subscription email sent to the address in `config.local.json` before the AMI builds start.
  - If `make bootstrap` stops waiting for confirmation, re-run it after confirming the subscription.
- `make bootstrap` and `make unbootstrap` accept Terraform options after `--` in `ARGS`.
  - For example `make bootstrap ARGS='-- -auto-approve'` will skip most confirmation prompts.

> [!WARNING]
> On a fresh account, activating the cost allocation tags in `make bootstrap` may fail at first.   
> That's a [documented AWS behavior](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/activating-tags.html). You might see an error like below.   
> In that case, retry `make bootstrap` every hour or so (up to 24 hours) until it succeeds.   

```bash
data.aws_iam_policy_document.alerts: Read complete after 0s [id=887766554]
╷
│ Error: updating Cost Explorer Cost Allocation Tag (mahdibm-materials-costs): operation error Cost Explorer: UpdateCostAllocationTagsStatus, https response error StatusCode: 400, RequestID: c6124113-ea3a-4f99-b5af-89399beb142e, api error ValidationException: Failed to update Cost Allocation Tag: Tag keys not found: mahdibm-materials-costs.
│
│   with aws_ce_cost_allocation_tag.bench,
│   on alerts.tf line 138, in resource "aws_ce_cost_allocation_tag" "bench":
│  138: resource "aws_ce_cost_allocation_tag" "bench" {
│
╵
make: *** [bootstrap] Error 1
``` 

### Checking Quotas

Run `make check-quota` and ensure your account has enough CPU quota.   
AWS can take a few hours to a few days to accept your cpu quota increases, but it typically isn't picky about them.  
Based on the CPUs in AWS bare-metal instances, a quota of at least 96 CPUs is recommended..

### Is Bootstrapping Done?

> [!NOTE]
> If you're waiting for `make bootstrap` to succeed, **YOU CAN'T CONTINUE** anymore for now. You're stuck!   
> Run `make bootstrap` every hour or so until it succeeds.   
> It all depends on how fast AWS can allocate the cost allocation tags.

### Preconfigured Images

- `make bootstrap` builds two private AMIs in parallel in your region, one for x86_64 and one for arm64.
  - The builders install Swift and the benchmark tools, apply the kernel settings and reboot if necessary.
  - This saves a reboot on bare-metal instances that can take 10+ minutes.
- `make up` requires both images to be up to date before launching a new instance.
  - If the Ubuntu source image or the setup changes, run `make bootstrap` again. It'll only rebuild the affected images.
- Like `make up`, `make bootstrap` accepts `--ssh-ip` to restrict SSH access to the builders.
  - By default it'll look up your public IPv4 address after you approve the build.

## Usage

After installation and `make bootstrap` have succeeded:

```bash
# login to AWS
make aws ARGS='login'
# compare instance types and hourly prices in the selected region if you want (not required)
# use "make list-machines ARGS='--help'" for full info
make list-machines ARGS='--min-gen 8 --pmu'
# pick a --name for each instance
# --type is required for a new instance
# --hours requested instance lifetime. Defaults to 0.5, at most 30
# --market is spot (default, much cheaper) or on-demand (pricier, no Spot Instance interruptions)
# for first try you can use `c9gd.medium` (Possibly ~$0.005/h)
# Or try `c9g.12xlarge` (full socket) (Possibly ~$0.5/h)
# Typically takes 3-5 minutes
make up ARGS='--name instance-c9gd --type c9gd.medium'
# make up ARGS='--name instance-c9g --type c9g.12xlarge'

# open a shell session on the instance
make ssh ARGS='--name instance-c9gd'
# destroy the session
# ALWAYS try to run this when you're done
make down ARGS='--name instance-c9gd'
```

> [!TIP]
> Using Spot Instances is healthy for your pocket and is typically worth it.   
> The only catch is that there's a risk that the instance is reclaimed by AWS at any time in which case your data on the machine will be lost.   
> You can then re-run `make up` to recreate a new instance.

A few more of the commands:

```bash
# add 2 more hours; capped at 30 hours remaining
make extend ARGS='--name instance-c9gd --additional-hours 2'
# sync any local changes to the instance via rsync
make sync ARGS='--name instance-c9gd'
# check AWS for instances and disks, and show the combined hourly costs
make status
# show one session's details
make status ARGS='--name instance-c9gd'
```

### Notable Behaviors

- `make up` launches instances from the [preconfigured images](#preconfigured-images), currently based on Ubuntu 26.04 LTS.
  - It takes 3-5 minutes typically, subject to instance availability from AWS if you're using spot instances.
- By default SSH is only allowed from your public IPv4 address.
  - Before looking up your address, `make up` asks for permission to contact [AWS's IP lookup service](https://docs.aws.amazon.com/cli/latest/userguide/cli-services-ec2-sg.html) at `checkip.amazonaws.com` to retrieve your public IPv4 address.
  - Pass `ARGS='--ssh-ip=self-ip'` to `make up` to skip the prompt, or if you're on a non-interactive terminal.
  - Pass your own comma-separated CIDRs, e.g. `--ssh-ip 11.22.33.0/24,19.12.43.114/32`, to skip the lookup too.
  - Pass `0.0.0.0/0` to allow all IPv4 addresses. This is discouraged.
  - If your IP changes mid-run, use `make up ARGS='--name <the-name> --ssh-ip self-ip'` to update access and resume the setup.
- `make list-machines ARGS='--min-gen 8 --max-cpu 96'` lists generations 8 and 9 with up to 96 vCPUs.
- Spot Instance creation defaults to the cheapest zone. `make up` lists the other prices too.
  - Both `make list-machines` and `make up` only consider Spot prices in zones that offer the instance type and have an available default subnet.
  - Pass e.g. `ARGS='--zone us-east-2b'` to `make up` to explicitly choose a zone.
- If EC2 reports insufficient instance capacity, `make up` retries 1 more time, then fails the command.
- See [EC2 Instance Types](https://aws.amazon.com/ec2/instance-types/) for all `--type` options that AWS offers.
- `make up`, `make status` and `make extend` include the root disk and public IPv4 address in the estimated and maximum costs.
  - Surplus CPU credits, data transfer and alerts are excluded. See [Costs Overview](#costs-overview).
- Each instance costs according to its spec. The cost can widely vary, from $0.01/hour or less, to ~$2.5+/hour for bare "metal" instances and higher.
- `make down` lists the benchmark sessions in this checkout. Press Enter to remove them all or Ctrl+C to cancel.
  - Use `make down ARGS='--name <the-name>'` to remove one session or `make down ARGS='--all-sessions'` to remove them all without prompting.
- After `make down`, you can check the costs in Cost Explorer. The shared resources, including the AMIs and their snapshots, will remain.
  - Filter by `mahdibm-materials-costs=session` to exclude bootstrap costs. For one session name, also filter by `mahdibm-materials-session-costs=<the-name>`.
- If `make up` fails, run `make up ARGS='--name <the-name>'` to resume it on the running instance.
  - If it still fails and you cannot get it to work and want to give up, run `make down ARGS='--name <the-name>'` to ensure all resources for that session are cleaned up.

On the instance:

- Your checkout is copied to `~/mahdibm-materials`.
  - Includes all files other than the git-ignored ones.
  - `~/mahdibm-materials.snapshot` describes the current copied folder.
  - These are simple copies and are not git-related.
  - `make sync` syncs the local checkout to the instance using `rsync`.
    - This includes uncommitted changes.
    - New files created on the instance such as `.build`, `.benchmarkBaselines`, stay untouched.
- A `swift` toolchain is installed on the instance. Includes `clang`.
- Some helpers are installed:
  - `run-with-priority <command>` runs a command on non-0 CPUs at SCHED_FIFO priority 80 and niceness -20.
  - `perf-mode set stable|burstable` sets power-management QoS, the cpufreq governor and boost if the instance supports them.
    - `stable` is the default on the instance. It turns **off** CPU Boost (aka Turbo/Precision Boost) for benchmark stability.
    - `burstable` tries to turn CPU Boost back on. It has have no effect on some CPUs.
    - When effective, `burstable` will allow the CPU clock frequency to burst up for a limited period of time.
  - `reserve-benchmark-cpus` runs at boot and dedicates CPU 0 to the system if possible.
    - User processes will use the other CPUs.
- `nosmt` `mitigations=off` `transparent_hugepage=never` kernel boot parameters are set.
- ASLR is off.
- Lots of background units are turned off to reduce noise.
- All users are allowed to read every hardware counter (`kernel.perf_event_paranoid = -1`).
- Prefer not to use these settings outside benchmarking contexts as they have system / security implications.
  - They simply help reduce variance in benchmark results.

### Running Benchmarks

After `make ssh ARGS='--name instance-c9gd'`, run benchmarks from the checkout with `run-with-priority <benchmark command>`.
Copy results back from the local repository root with `scp -F infra/.sessions/instance-c9gd/ssh_config bench:mahdibm-materials/<path> .` If you want. For the legacy `default` session, use `infra/.session/ssh_config`.

> [!TIP]
> A fresh instance's bash history is populated with some default commands.\
> For example you can press ↑ once and you'll get  `run-with-priority swift package benchmark` for free.

## Uninstallation

To uninstall, run `make down ARGS='--all-sessions'` first, then run `make unbootstrap`. Review both prompts.
This removes the alerts, email subscription, budget, shared schedule group, scheduler role, private AMIs and their snapshots. It also deactivates the cost allocation tags.

## Layout

| Path                                 | Applied by                 | What it does                                                                              |
| ------------------------------------ | -------------------------- | ----------------------------------------------------------------------------------------- |
| `infra/terraform/bootstrap/`         | `make bootstrap`           | Sets up shared alerts, AWS budget, cost allocation tags, schedule group, the scheduler's role + more |
| `infra/ansible/ami.py`               | `make bootstrap/up/unbootstrap` | Checks, builds and retires private benchmark images                                      |
| `infra/terraform/bootstrap/`         | `make unbootstrap`         | Removes the shared resources and deactivates the cost allocation tags                     |
| `infra/terraform/`                   | `make up/extend/down`      | Manages the instance, SSH access, alerts and scheduled termination for each session       |
| `infra/ansible/`                     | `make up/extend/down/status/sync` | Sets up the instance, copies local checkout + more                                 |
| `infra/ansible/inventory/group_vars/all.yml`   |                  | Reference place for Ansible constants                                                     | 
| `infra/terraform/modules/constants/` |                            | Reference place for Terraform constant names and ARNs                                     |
| `ansible.cfg`                        | your editor, not `make`    | Lets editors (e.g. VS Code's Ansible extension) find `infra/ansible`'s collections and roles |

- Terraform states and caches, session info (`infra/.sessions/<name>/`) and AMI records (`infra/.amis/`) are local and git-ignored.
  - Keep them until cleanup succeeds.

## Billing Guards

- SNS subscription sends alerts to you; see below.
  - `make up` requires that the SNS topic has a confirmed subscription for `bootstrap.alerts_email` in `config.local.json` (i.e. you've confirmed the email AWS sends to you).
- Each named session has its own instance and schedule group. All sessions share one alerts topic and monthly budget.
- `make up` prints the instance type and approximate session costs before launching the instance.
- Instances start with a lifetime of 20 minutes to 30 hours, 30 minutes by default.
  - `make extend` can add more time, capped at 30 hours remaining.
- The instance will try to power off and terminate itself at the deadline to stop the bills.
- EventBridge Scheduler will also try to terminate the instance at the deadline.
  - If it fails, the setup will try to alert you via email (see below).
- `make down` will try to destroy the **session** and terminate the billable materials.
  - It'll then check to ensure the resources are indeed gone, and will fail otherwise.
  - AWS continues to charge for the AMI snapshots until `make unbootstrap` removes them. See [Costs Overview](#costs-overview).

### Alerts

| Email                      | When                                                                                                                                                                                                               |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Spot Instance interruption | AWS warns that it will interrupt the current benchmark instance. [Notices are best effort](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html), and email can arrive late. |
| Terminates in 15 min       | 15 minutes before the deadline                                                                                                                                                                                     |
| Schedule failed            | AWS reports a failed call to send the 15-minute warning or terminate the benchmark instance.                                                                                                                       |
| Budget exceeded            | This month's cost of resources with `mahdibm-materials-costs` tags passes the budget amount(s) you set in the config file                                                                                          |

- Session alerts come through the SNS topic and end with SNS's unsubscribe link.
- Alerts for named sessions include the session name and instance ID. An old email can arrive after you've reused the name for a new instance.
- `make down` removes the session alerts. The monthly budget stays active so it can catch delayed charges.
- Budgets uses AWS billing data that is "updated at least once per day" ([Budgets best practices](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-best-practices.html)).
  - So budget alerts are usually sent with some hours of delay.

## Permissions

- Your AWS login stays on your own computer.
- The setup creates no AWS user for its own, and doesn't copy the login session to the ephemeral instance.
- The instance has no AWS access. It has no instance role so it can't peek at the AWS account's resources.
- `make aws ARGS='login'` requires the AWS-managed `SignInLocalDevelopmentAccess` policy ([AWS CLI docs](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html)) if you're not root (which you shouldn't be).
- Tables exclude `sts:GetCallerIdentity` which runs frequently for self-awareness and doesn't require a permission.

### AWS Calls

| Target                       | What it might call                                                                                                                                                                                                                                                                                                                |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `make bootstrap`             | Terraform + `ec2:DescribeVpcs`, `sns:ListTagsForResource` via Ansible, `ssm:GetParameter`, `pricing:GetProducts`                                                                                                                                                                                                                  |
| `make bootstrap`             | `ec2:DescribeInstances`, `ec2:DescribeImages`, `ec2:DescribeSnapshots`, `ec2:DescribeImageAttribute`, `ec2:DescribeSnapshotAttribute` (AMI checks), `ec2:DeregisterImage`, `ec2:DeleteSnapshot` (AMI cleanup)                                                                                                                     |
| `make bootstrap`             | On-Demand `make up` + `make down` for AMI builders, `ec2:DescribeVolumes`, `ec2:CreateTags` on AMIs and snapshots                                                                                                                                                                                                                 |
| `make bootstrap`             | [`ec2:StopInstances`](https://docs.aws.amazon.com/cli/latest/reference/ec2/stop-instances.html), [`ec2:CreateImage`](https://docs.aws.amazon.com/cli/latest/reference/ec2/create-image.html) (both checked with `--dry-run` before setting up the builder)                                                                        |
| `make unbootstrap`           | Terraform + `ec2:DescribeInstances`, `ec2:DescribeVolumes`, `scheduler:ListSchedules`, `scheduler:ListScheduleGroups`, `tag:GetResources` via Ansible |
| `make unbootstrap`           | `ec2:DescribeImages`, `ec2:DescribeSnapshots`, `ec2:DescribeImageAttribute`, `ec2:DescribeSnapshotAttribute` (AMI checks), `ec2:DeregisterImage`, `ec2:DeleteSnapshot` (AMI cleanup), `make down` for abandoned builders                                                                                                          |
| `make aws`                   | The AWS CLI command that is passed via `ARGS`                                                                                                                                                                                                                                                                                     |
| `make check-quota`           | `ec2:DescribeInstances`, `servicequotas:GetServiceQuota`, `servicequotas:ListRequestedServiceQuotaChangeHistoryByQuota`, `iam:GetRole` (Spot Instances) via Ansible |
| `make prepare-for-bootstrap` | `make check-quota` + `sns:ListTagsForResource`, `ce:ListCostAllocationTags` via Ansible                                                                                                                                                                                                                                           |
| `make list-machines`         | `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings`, `ec2:DescribeSubnets`, `ec2:DescribeSpotPriceHistory`, `pricing:GetProducts` via Ansible                                                                                                                                                                        |
| `make up`                    | Terraform + `ec2:DescribeInstances`, `ec2:DescribeSpotPriceHistory`, `ec2:TerminateInstances` (failed launch), `scheduler:GetSchedule`, `tag:GetResources` via Ansible, then SSH                                                                                                                                                  |
| `make up`                    | `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings`, `ec2:DescribeSubnets`, `ec2:DescribeVpcs`, `ec2:DescribeVolumes`, `scheduler:ListSchedules`, `scheduler:ListScheduleGroups`, `sns:GetTopicAttributes`, `sns:ListSubscriptionsByTopic`, `pricing:GetProducts`, `signin:ListSessions`, `iam:GetRole`, `servicequotas:GetServiceQuota` via Ansible |
| `make up`                    | `ssm:GetParameter`, `ec2:DescribeImages`, `ec2:DescribeSnapshots`, `ec2:DescribeImageAttribute`, `ec2:DescribeSnapshotAttribute` (new sessions). See also [Spot permissions for customer-managed keys](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/service-linked-roles-spot-instance-requests.html).                     |
| `make extend`                | Terraform + `ec2:DescribeInstances`, `ec2:DescribeSpotPriceHistory`, `scheduler:GetSchedule`, `signin:ListSessions` via Ansible, then SSH                                                                                                                                                                                         |
| `make down`                  | Terraform + `ec2:DescribeInstances`, `ec2:DescribeVolumes`, `ec2:TerminateInstances`, `scheduler:ListSchedules`, `scheduler:ListScheduleGroups`, `tag:GetResources` via Ansible |
| `make status`                | `ec2:DescribeInstances`, `ec2:DescribeVolumes`, `ec2:DescribeSpotPriceHistory`, `ec2:DescribeInstanceTypes`, `pricing:GetProducts`, `scheduler:GetSchedule` via Ansible                                                                                                                                                           |
| `make ssh`, `make sync`      | Only SSH                                                                                                                                                                                                                                                                                                                          |

### AWS Calls of Terraform

The tables list IAM actions per resource.   

Bootstrap's Terraform stack:

| Resource                       | Create Actions                                                                         | Read Actions                                                          | Delete Actions                                                |
| ------------------------------ | -------------------------------------------------------------------------------------- | --------------------------------------------------------------------- | ------------------------------------------------------------- |
| `aws_sns_topic`                | `sns:CreateTopic`, `sns:TagResource`, `sns:SetTopicAttributes`                         | `sns:GetTopicAttributes`, `sns:ListTagsForResource`                   | `sns:DeleteTopic`                                             |
| `aws_sns_topic_policy`         | `sns:SetTopicAttributes`                                                               | `sns:GetTopicAttributes`                                              | `sns:SetTopicAttributes`                                      |
| `aws_sns_topic_subscription`   | `sns:Subscribe`, `sns:GetSubscriptionAttributes`                                       | `sns:GetSubscriptionAttributes`                                       | `sns:Unsubscribe`                                             |
| `aws_ce_cost_allocation_tag`   | `ce:UpdateCostAllocationTagsStatus`                                                    | `ce:ListCostAllocationTags`                                           | `ce:UpdateCostAllocationTagsStatus` (sets the tag inactive)   |
| `aws_budgets_budget`           | `budgets:ModifyBudget`, `budgets:TagResource`, `budgets:ViewBudget`                    | `budgets:ViewBudget`, `budgets:ListTagsForResource`                   | `budgets:ModifyBudget`                                        |
| `aws_scheduler_schedule_group` | `scheduler:CreateScheduleGroup`, `scheduler:TagResource`, `scheduler:GetScheduleGroup` | `scheduler:GetScheduleGroup`, `scheduler:ListTagsForResource`         | `scheduler:DeleteScheduleGroup`, `scheduler:GetScheduleGroup` |
| `aws_iam_role`                 | `iam:CreateRole`, `iam:TagRole`, `iam:GetRole`, `iam:UpdateAssumeRolePolicy`                | `iam:GetRole`, `iam:ListRolePolicies`, `iam:ListAttachedRolePolicies` | `iam:ListInstanceProfilesForRole`, `iam:DeleteRole`           |
| `aws_iam_role_policy`          | `iam:PutRolePolicy`                                                                    | `iam:GetRolePolicy`                                                   | `iam:DeleteRolePolicy`                                        |

Session's Terraform stack:

| Resource                                       | Create and Update Actions                                                                                                                                                              | Read Actions                                                                                                                                                                                                                      | Delete Actions                                                                                    |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `aws_key_pair`                                 | `ec2:ImportKeyPair`, `ec2:CreateTags`                                                                                                                                                  | `ec2:DescribeKeyPairs`                                                                                                                                                                                                            | `ec2:DeleteKeyPair`                                                                               |
| `aws_security_group`                           | `ec2:CreateSecurityGroup`, `ec2:CreateTags`, `ec2:DescribeSecurityGroups`, `ec2:RevokeSecurityGroupEgress` (AWS's default rules)                                                       | `ec2:DescribeSecurityGroups`                                                                                                                                                                                                      | `ec2:DescribeNetworkInterfaces`, `ec2:DeleteSecurityGroup`, `ec2:DescribeSecurityGroups`          |
| `aws_vpc_security_group_ingress_rule`          | `ec2:AuthorizeSecurityGroupIngress`, `ec2:ModifySecurityGroupRules`, `ec2:CreateTags`                                                                                                                                  | `ec2:DescribeSecurityGroupRules`                                                                                                                                                                                                  | `ec2:RevokeSecurityGroupIngress`                                                                  |
| `aws_vpc_security_group_egress_rule`           | `ec2:AuthorizeSecurityGroupEgress`, `ec2:CreateTags`                                                                                                                                   | `ec2:DescribeSecurityGroupRules`                                                                                                                                                                                                  | `ec2:RevokeSecurityGroupEgress`                                                                   |
| `aws_instance`                                 | `ec2:DescribeImages`, `ec2:RunInstances`, `ec2:CreateTags`, `ec2:DescribeInstances`, `ec2:ModifyInstanceAttribute`                                                                     | `ec2:DescribeInstances`, `ec2:DescribeInstanceTypes`, `ec2:DescribeVpcs`, `ec2:DescribeVolumes`, `ec2:DescribeInstanceAttribute`, plus possibly `ec2:DescribeInstanceCreditSpecifications` and `ec2:DescribeSpotInstanceRequests` | `ec2:TerminateInstances`, `ec2:DescribeInstances`, plus `ec2:CancelSpotInstanceRequests` for Spot Instances |
| `aws_cloudwatch_metric_alarm`                  | `cloudwatch:PutMetricAlarm`, `cloudwatch:TagResource`                                                                                                                                  | `cloudwatch:DescribeAlarms`, `cloudwatch:ListTagsForResource`                                                                                                                                                                     | `cloudwatch:DeleteAlarms`                                                                         |
| `aws_cloudwatch_event_rule` (Spot Instances)   | `events:PutRule`, `events:TagResource`, `events:DescribeRule`                                                                                                                          | `events:DescribeRule`, `events:ListTagsForResource`                                                                                                                                                                               | `events:DeleteRule`                                                                               |
| `aws_cloudwatch_event_target` (Spot Instances) | `events:PutTargets`                                                                                                                                                                    | `events:ListTargetsByRule`                                                                                                                                                                                                        | `events:RemoveTargets`                                                                            |
| `aws_scheduler_schedule_group` (named sessions) | `scheduler:CreateScheduleGroup`, `scheduler:TagResource`, `scheduler:GetScheduleGroup` | `scheduler:GetScheduleGroup`, `scheduler:ListTagsForResource` | `scheduler:DeleteScheduleGroup`, `scheduler:GetScheduleGroup` |
| `aws_scheduler_schedule`                       | `scheduler:CreateSchedule`, `scheduler:UpdateSchedule` (for `make extend`), `iam:PassRole` on the Scheduler's role                                                                     | `scheduler:GetSchedule`                                                                                                                                                                                                           | `scheduler:DeleteSchedule`                                                                        |
| data sources                                   | `ec2:DescribeInstanceTypes`, `ec2:DescribeInstanceTypeOfferings`, `ec2:DescribeVpcs`, `ec2:DescribeVpcAttribute`, `ec2:DescribeRouteTables`, `ec2:DescribeSubnets`                     |                                                                                                                                                                                                                                   |                                                                                                   |

### Roles

The setup creates a `mahdibm-materials-scheduler` role which is assumed only by EventBridge Scheduler.

| Action                  | Granted On Resource                                         | Granted On Condition                                 |
| ----------------------- | ------------------------------------------------ | ----------------------------------------- |
| `ec2:TerminateInstances` | `arn:aws:ec2:<region>:<account>:instance/*`     | `aws:ResourceTag/Project = mahdibm-materials` and `aws:ResourceTag/mahdibm-materials-costs = session` |
| `sns:Publish`           | the alerts topic                                 |                                           |


## Costs Overview

- **AMIs** add the following estimated costs.
  - `make bootstrap` will show more accurate estimates based on your own region.
  - ~$0.015 to build both images in `us-east-2`. Each builder ran for ~5 minutes. After it stopped, AWS took another ~11 minutes to create its snapshot.
  - ~$1.09/month for [snapshot storage](https://aws.amazon.com/ebs/pricing/) in `us-east-2`. The snapshots measured 11.06 GiB for x86 and 10.68 GiB for Arm.
- **EC2 instance**: the price that `make up` prints.
  - See [EC2 Spot pricing](https://aws.amazon.com/ec2/spot/pricing/) or [EC2 On-Demand pricing](https://aws.amazon.com/ec2/pricing/on-demand/) if you used `--market on-demand` for more info.
- **Root disk**: 20 GiB gp3 by default, ~$0.0022 / hour on `us-east-2`. See [EBS pricing](https://aws.amazon.com/ebs/pricing/).
  - Use `root_volume_size_gib` in `infra/config.local.json` to modify the disk size.
- **Public IPv4 address**: $0.005 per hour. See [AWS price list for VPC in us-east-2](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/us-east-2/index.json).
- **Surplus CPU credits** may cost extra on [burstable (t) instances in Unlimited mode](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/burstable-performance-instances-unlimited-mode-concepts.html).
- **Data transfer** to the internet is [free for the first 100 GB per month](https://aws.amazon.com/ec2/pricing/on-demand/), shared across AWS services and regions.
  - Inbound transfers (e.g. extra Swift toolchain downloads) don't count towards this outbound allowance.
- **The alerts**: free if you stay within their generous limits.
  - SNS: 1,000 emails per month for free, then $2.00 per 100,000. See [AWS price list for SNS in us-east-2](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonSNS/current/us-east-2/index.json).
  - Scheduler: 14 million invocations per month for free. See [EventBridge pricing](https://aws.amazon.com/eventbridge/pricing/).
  - CloudWatch alarm: free for the account's first 10 alarms, then $0.10 / month / alarm. See [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/).
  - EventBridge: AWS's own events are free.
  - Budgets: monitoring is free. See [Budgets pricing](https://aws.amazon.com/aws-cost-management/aws-budgets/pricing/).

## Instance Type Options

See [EC2 Instance Types](https://aws.amazon.com/ec2/instance-types/) for all `--type` options that AWS offers.
Here are a few of them.   
`make up` looks up the prices on-the-fly and informs you.   

> [!TIP]
> You can use `make list-machines` to retrieve a list of candidate instance types.   
> For example: `make list-machines ARGS='--min-gen 8 --pmu'`.\
> Ensure you're logged in, via `make aws ARGS='login'`.   
> Use `make list-machines ARGS='--help'` for more info.   


| Type             | CPU                        | Architecture | vCPUs | On-Demand USD/h | Spot USD/h | Hardware counters |
| ---------------- | -------------------------- | ------------ | ----- | --------------- | ---------- | ----------------- |
| `c7i.metal-24xl` | Intel Xeon Sapphire Rapids | x86_64       | 96    | ~4.28           | ~1.28      | all               |
| `c8a.metal-24xl` | AMD EPYC 9R45              | x86_64       | 96    | ~5.17           | ~1.65      | all               |
| `c8i.metal-48xl` | Intel Xeon 6               | x86_64       | 192   | ~9.00           | ~0.90      | all               |
| `c8g.metal-24xl` | AWS Graviton4              | arm64        | 96    | ~3.82           | ~1.34      | all               |
| `c9g.12xlarge`   | AWS Graviton5              | arm64        | 48    | ~2.08           | ~0.57      | all               |
| `c7g.metal`      | AWS Graviton3              | arm64        | 64    | ~2.31           | ~0.60      | all               |
| `c7i.xlarge`     | Intel Xeon Sapphire Rapids | x86_64       | 4     | ~0.18           | ~0.06      | a reduced set     |
| `c8g.xlarge`     | AWS Graviton4              | arm64        | 4     | ~0.16           | ~0.06      | a reduced set     |

- Prices can differ for different regions on different months, so take those as mere hints.
  - Prices above are for `us-east-2` (Ohio) in December 2026.
  - Spot prices move all the time. `make up` prints the current one. `make status` and `make extend` also mention the updated price.
  - Spot prices differ per region and type. `eu-north-1` (Stockholm) was 50+% cheaper, but supports no `c8a.metal-24xl` or `c9g.12xlarge`.
  - The region comes from the AWS profile. You can `make unbootstrap` and re-do the infra in a new region.
- The ones with `metal` are bare metal instances typically granting you access to the whole socket/chipset without a hypervisor.
  - Some non-metal sizes also have all hardware counters ([AWS Graviton performance runbook](https://aws.github.io/graviton/perfrunbook/debug_hw_perf.html)) but it typically doesn't help the pricing anyway.
  - Some other small instances like `c9gd.medium` which can cost only $0.005 / hour as a Spot Instance also support most PMUs.
- `nosmt` which is set on all instances disables Simultaneous Multithreading (aka Hyper-threading) so will halve the CPU count number for most Intel and some AMD instances which have 2 threads per core.
- [EC2 Mac instances](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-mac-instances.html) aren't supported.
  - You can't rent a Mac instance for less than 24 hours.
  - They'll require additional AMI costs which most users will never use anyways.
  - Furthermore, parts of the project will need to adjust themselves to macOS, such as scripts.
  - So for now I've concluded Mac instances are not worth supporting.

## Known Limits

- OS and SSH hardening aren't supported as they're not worth the resources and additional startup time.
  - These benchmark machines are short-lived and SSH access defaults to the caller's public IP anyway.
  - Benchmark settings disable some security protections to ensure less fluctuations in benchmark results.
- Your looked-up IPv4 address is stored in the local git-ignored session variables and Terraform state and in the EC2 security group, if you omit `--ssh-ip` or use `--ssh-ip self-ip`.
  - This is to limit the SSH access to your public IP address.
  - The SSH key exchange is post-quantum only when your OpenSSH is updated and supports it.
- Always run `make down ARGS='--name instance-c9gd'` with your session's name when done, to fully stop the session alerts and avoid other false-positives.
  - Even after when AWS reclaims a Spot Instance.
- The budget can only see costs related to the allocation tag, after the `mahdibm-materials-costs` tag key is activated.
  - It typically has a delay of a few hours. So related alerts will also have delays.
