import json

from ansible.errors import AnsibleFilterError


EC2_RESOURCES = {
    "aws_instance.bench": ("describe-instances", "instance-id", "Reservations[].Instances[]", "InstanceId"),
    "aws_key_pair.session": ("describe-key-pairs", "key-name", "KeyPairs", "KeyPairId"),
    "aws_security_group.ssh": ("describe-security-groups", "group-id", "SecurityGroups", "GroupId"),
    "aws_vpc_security_group_ingress_rule.ssh": ("describe-security-group-rules", "security-group-rule-id", "SecurityGroupRules", "SecurityGroupRuleId"),
    "aws_vpc_security_group_egress_rule.all": ("describe-security-group-rules", "security-group-rule-id", "SecurityGroupRules", "SecurityGroupRuleId"),
}


def bench_state_resources(raw):
    resources = {}
    for resource in json.loads(raw).get("resources", []):
        if resource["mode"] != "managed":
            continue
        address = ".".join(filter(None, (resource.get("module"), resource["type"], resource["name"])))
        resources[address] = [instance["attributes"] for instance in resource["instances"]]
    return resources


def bench_bootstrap_target(raw):
    resources = json.loads(raw).get("resources", [])
    target = {}
    for resource in resources:
        if resource.get("module") or resource["mode"] != "data" or resource["name"] != "current":
            continue
        if resource["type"] == "aws_caller_identity":
            target["account"] = resource["instances"][0]["attributes"]["account_id"]
        elif resource["type"] == "aws_region":
            attributes = resource["instances"][0]["attributes"]
            target["region"] = attributes.get("region") or attributes.get("name")
    target["managed"] = any(resource["mode"] == "managed" and resource["instances"] for resource in resources)
    return target


def bench_scope_checks(resources, project, group, name, account, region):
    checks = []
    known = {"instances": [], "volumes": [], "schedules": [], "groups": [], "tagged": []}
    arn_prefix = f"{region}:{account}"
    group_arn = f"arn:aws:scheduler:{arn_prefix}:schedule-group/{group}"
    topic_arn = f"arn:aws:sns:{arn_prefix}:{project}-alerts"
    role_arn = f"arn:aws:iam::{account}:role/{project}-scheduler"
    spot_rule = f"{project}-spot-interruptions" if name == "default" else f"{project}-spot-session-{name}"
    alarm_name = f"{project}-schedule-errors" if name == "default" else f"{project}-schedule-errors-{name}"
    sg_ids = {r["id"] for r in resources.get("aws_security_group.ssh", [])}
    instance_ids = {r["id"] for r in resources.get("aws_instance.bench", [])}
    key_name = project if name == "default" else f"{project}-{name}"
    sg_name = f"{project}-ssh" if name == "default" else f"{project}-ssh-{name}"

    for address, records in resources.items():
        for record in records:
            resource_id = record["id"]
            if address in EC2_RESOURCES:
                operation, id_filter, query, id_field = EC2_RESOURCES[address]
                filter_value = resource_id
                attached_volumes = []
                if address == "aws_instance.bench":
                    if record.get("arn") not in (None, "", f"arn:aws:ec2:{arn_prefix}:instance/{resource_id}"):
                        raise AnsibleFilterError("The saved instance ARN does not match the account and region.")
                    known["instances"].append(resource_id)
                    for volume in record.get("root_block_device") or []:
                        volume_id = volume.get("volume_id")
                        if volume_id:
                            known["volumes"].append(volume_id)
                            attached_volumes.append(volume_id)
                            checks.append({"id": volume_id, "kind": "ec2", "id_field": "VolumeId", "argv": [
                                "ec2", "describe-volumes", "--filters", f"Name=volume-id,Values={volume_id}", "--query", "Volumes",
                            ]})
                elif address == "aws_key_pair.session":
                    if record.get("key_name") != key_name or resource_id != key_name:
                        raise AnsibleFilterError("The saved key pair name does not match the selected session.")
                    resource_id = record.get("key_pair_id")
                    filter_value = key_name
                    known["tagged"].extend(f"arn:aws:ec2:{arn_prefix}:key-pair/{value}" for value in (resource_id, key_name))
                elif address == "aws_security_group.ssh":
                    if record.get("name") != sg_name or record.get("owner_id") != account:
                        raise AnsibleFilterError("The saved security group does not match the selected session.")
                    known["tagged"].append(f"arn:aws:ec2:{arn_prefix}:security-group/{resource_id}")
                elif record.get("security_group_id") not in sg_ids:
                    raise AnsibleFilterError("A saved security group rule belongs to a different security group.")
                if not resource_id or any(character in resource_id for character in ",*?"):
                    raise AnsibleFilterError(f"Terraform has no usable ID for {address}.")
                checks.append({"id": resource_id, "kind": "ec2", "id_field": id_field, "volumes": attached_volumes, "argv": [
                    "ec2", operation, "--filters", f"Name={id_filter},Values={filter_value}", "--query", query,
                ]})
            elif address == "aws_scheduler_schedule_group.session" and name != "default" and resource_id == group and record.get("arn") == group_arn:
                known["groups"].append(group)
                checks.append({"id": group, "kind": "tags", "argv": ["scheduler", "list-tags-for-resource", "--resource-arn", group_arn]})
            elif address in ("aws_scheduler_schedule.terminate", "aws_scheduler_schedule.warning"):
                schedule_name = address.rsplit(".", 1)[1]
                schedule_arn = f"arn:aws:scheduler:{arn_prefix}:schedule/{group}/{schedule_name}"
                if record.get("arn") != schedule_arn or record.get("group_name") != group or record.get("name") != schedule_name:
                    raise AnsibleFilterError("A saved schedule does not match the selected session and schedule group.")
                known["schedules"].append(schedule_name)
                checks.append({"id": schedule_name, "kind": "schedule", "argv": [
                    "scheduler", "get-schedule", "--group-name", group, "--name", schedule_name,
                ], "arn": schedule_arn, "role": role_arn, "topic": topic_arn, "instances": sorted(instance_ids)})
            elif address == "aws_cloudwatch_event_rule.spot_interruptions" and resource_id == spot_rule:
                arn = f"arn:aws:events:{arn_prefix}:rule/{spot_rule}"
                if record.get("arn") != arn:
                    raise AnsibleFilterError("The saved Spot interruption rule ARN does not match the selected session.")
                known["tagged"].append(arn)
                checks.append({"id": spot_rule, "kind": "tags", "argv": ["events", "list-tags-for-resource", "--resource-arn", arn]})
            elif address == "aws_cloudwatch_metric_alarm.schedule_errors" and resource_id == alarm_name:
                arn = f"arn:aws:cloudwatch:{arn_prefix}:alarm:{alarm_name}"
                if record.get("arn") != arn:
                    raise AnsibleFilterError("The saved CloudWatch alarm ARN does not match the selected session.")
                known["tagged"].append(arn)
                checks.append({"id": alarm_name, "kind": "tags", "argv": ["cloudwatch", "list-tags-for-resource", "--resource-arn", arn]})
            elif address == "aws_cloudwatch_event_target.spot_interruptions" and record.get("rule") == spot_rule and record.get("arn") == topic_arn:
                if not resources.get("aws_cloudwatch_event_rule.spot_interruptions"):
                    raise AnsibleFilterError("The saved Spot notification target has no matching rule in Terraform state.")
            elif address not in ("time_offset.deadline", "ansible_host.bench"):
                raise AnsibleFilterError(f"Terraform has an unexpected resource at {address} for this session.")
    return {"checks": checks, **known}


def bench_live_ownership(results, project_tag, project, session_tag, name):
    mismatches = []
    instances = []
    for result in results:
        check = result["item"]
        if result["rc"] != 0:
            continue
        response = json.loads(result["stdout"])
        if check["kind"] == "schedule":
            target = response.get("Target", {})
            payload = json.loads(target.get("Input", "{}"))
            if check["id"] == "terminate":
                instance_ids = payload.get("InstanceIds", [])
                allowed = (
                    target.get("Arn") == "arn:aws:scheduler:::aws-sdk:ec2:terminateInstances"
                    and len(instance_ids) == 1 and instance_ids[0] in check["instances"]
                )
            else:
                allowed = (
                    target.get("Arn") == "arn:aws:scheduler:::aws-sdk:sns:publish"
                    and payload.get("TopicArn") == check["topic"]
                )
            if not allowed or response.get("Arn") != check["arn"] or target.get("RoleArn") != check["role"]:
                mismatches.append(check["id"])
            continue
        records = response if check["kind"] == "ec2" else [response]
        for record in records:
            raw_tags = record.get("Tags", [])
            tags = {tag["Key"]: tag["Value"] for tag in raw_tags} if isinstance(raw_tags, list) else raw_tags
            session_matches = session_tag not in tags if name == "default" else tags.get(session_tag) == name
            id_matches = check["kind"] != "ec2" or record.get(check["id_field"]) == check["id"]
            volumes = {
                device["Ebs"]["VolumeId"] for device in record.get("BlockDeviceMappings", [])
                if device.get("Ebs", {}).get("DeleteOnTermination")
            }
            volumes_match = not volumes.difference(check.get("volumes", []))
            if tags.get(project_tag) != project or not session_matches or not id_matches or not volumes_match:
                mismatches.append(check["id"])
            elif check.get("id_field") == "InstanceId" and record["State"]["Name"] != "terminated":
                instances.append(record["InstanceId"])
    return {"mismatches": mismatches, "instances": instances}


def bench_unknown_sessions(instances, volumes, schedules, groups, names, project, session_tag):
    known_groups = {f"{project}-session-{name}" for name in names if name != "default"}
    known_tags = {None if name == "default" else name for name in names}
    unknown = [group[0] for group in groups if group[0] not in known_groups]
    for resource in instances + volumes:
        tags = {tag["Key"]: tag["Value"] for tag in resource[2]}
        if tags.get(session_tag) not in known_tags:
            unknown.append(resource[0])
    if schedules and "default" not in names:
        unknown.extend(f"{project}/{schedule[0]}" for schedule in schedules)
    return unknown


def bench_alerts_policy_matches(policy, topic_arn, account, sources):
    statements = {statement.get("Sid"): statement for statement in policy.get("Statement", [])}
    for source in sources:
        statement = statements.get(source["sid"], {})
        condition = statement.get("Condition", {})
        expected = (
            (statement.get("Action"), ["SNS:Publish"]),
            (statement.get("Resource"), [topic_arn]),
            (statement.get("Principal", {}).get("Service"), [source["service"]]),
            (condition.get("ArnLike", {}).get("aws:SourceArn"), source["arns"]),
        )
        if source["sid"] == "CloudWatchAlarms":
            expected += ((condition.get("StringEquals", {}).get("aws:SourceAccount"), [account]),)
        if statement.get("Effect") != "Allow" or any(
            sorted(actual if isinstance(actual, list) else [actual]) != sorted(wanted)
            for actual, wanted in expected
        ):
            return False
    return True


class FilterModule:
    def filters(self):
        return {
            "bench_state_resources": bench_state_resources,
            "bench_bootstrap_target": bench_bootstrap_target,
            "bench_scope_checks": bench_scope_checks,
            "bench_live_ownership": bench_live_ownership,
            "bench_unknown_sessions": bench_unknown_sessions,
            "bench_alerts_policy_matches": bench_alerts_policy_matches,
        }
