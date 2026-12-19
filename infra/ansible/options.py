import argparse
import ipaddress
import os
import re
import sys
from functools import partial
from itertools import islice


MAX_HOURS = 30
SSH_FLAGS = "46AaCfGgKkMNqsTtVvXxYyZ"
SSH_OPTIONS_WITH_VALUES = "BbcDEeFIiJLlmOoPpQRSwW"
STDERR_COLORS = {"red": "\033[1;31m", "yellow": "\033[1;33m", "blue": "\033[1;34m", "cyan": "\033[1;36m"}


def stderr_text(text, color=None):
    if not sys.stderr.isatty() or os.environ.get("TERM", "dumb") == "dumb":
        return text
    if os.environ.get("NO_COLOR") or os.environ.get("PYTHON_COLORS") == "0":
        return text
    style = STDERR_COLORS[color] if color else ""
    reset = "\033[0m"
    text = re.sub(r"`[^`\n]+`", STDERR_COLORS["cyan"] + r"\g<0>" + (style or reset), text)
    return f"{style}{text}{reset}" if style else text


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.color = False
        usage, _, guidance = self.format_usage().partition("\n")
        diagnostic = stderr_text(f"error: {message}", "red")
        self.exit(2, f"{stderr_text(usage, 'cyan')}\n{stderr_text(guidance)}{self.prog}: {diagnostic}\n")


class StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if hasattr(namespace, self.dest):
            parser.error(f"{option_string} cannot be used more than once")
        setattr(namespace, self.dest, self.const if self.nargs == 0 else values)


def valid_session_name(name, *, existing=False):
    if not existing and (".-" in name or "-." in name):
        return False
    return ".." not in name and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,30}[a-z0-9])?", name) is not None


def session_name(value, *, existing=False):
    if not valid_session_name(value, existing=existing):
        raise argparse.ArgumentTypeError(
            "expected 1–32 lowercase ASCII letters, digits, hyphens or dots. "
            "Each part separated by dots must start and end with a letter or digit"
        )
    return value


def instance_type(value):
    if not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9-]+", value):
        raise argparse.ArgumentTypeError("expected an EC2 instance type like c9gd.medium")
    return value


def availability_zone(value):
    if not re.fullmatch(r"[a-z]{2}(-[a-z0-9]+)+-[0-9]+[a-z]", value):
        raise argparse.ArgumentTypeError("expected an availability zone like us-east-2b")
    return value


def whole_hours(value):
    if not re.fullmatch(r"[1-9][0-9]{0,2}", value):
        raise argparse.ArgumentTypeError("expected a positive whole number of hours")
    return value


def ssh_ranges(value):
    if value == "self-ip":
        return value
    networks = []
    for cidr in value.split(","):
        address, _, prefix = cidr.partition("/")
        if not re.fullmatch(r"[0-9A-Fa-f:.]+", address) or not re.fullmatch(r"0|[1-9][0-9]{0,2}", prefix):
            raise argparse.ArgumentTypeError("expected self-ip or comma-separated IPv4 and IPv6 CIDRs")
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError as error:
            raise argparse.ArgumentTypeError(f"invalid CIDR: {cidr}") from error
    if not any(network.version == 4 for network in networks):
        raise argparse.ArgumentTypeError("include at least one IPv4 CIDR")
    return ",".join(map(str, networks))


def split_ssh_options(parser, arguments):
    selectors, ssh_options = [], []
    remaining = iter(arguments)
    for argument in remaining:
        if argument in ("--name", "-n"):
            selectors.append(argument)
            selectors.extend(islice(remaining, 1))
        elif argument.startswith(("--name=", "-n")) or argument in ("-h", "--help"):
            selectors.append(argument)
        elif len(argument) > 1 and argument.startswith("-"):
            ssh_options.append(argument)
            for index, flag in enumerate(argument[1:], start=2):
                if flag in SSH_OPTIONS_WITH_VALUES:
                    if index == len(argument):
                        value = next(remaining, None)
                        if value is None:
                            parser.error(f"SSH option -{flag} requires a value")
                        ssh_options.append(value)
                    break
                if flag not in SSH_FLAGS:
                    parser.error(f"unrecognized SSH option: {argument}")
        else:
            parser.error(f"put the remote command after --: {argument}")
    return selectors, ssh_options


def parse_options(target, arguments):
    parser = ArgumentParser(
        prog=f"make {target}",
        description="Create a session with --type or resume an existing session without it." if target == "up" else None,
        allow_abbrev=False,
        argument_default=argparse.SUPPRESS,
    )
    if target == "ssh":
        parser.usage = (
            "%(prog)s ARGS='-n NAME [ssh-options] [-- remote-command [arguments]]'\n"
            "Put SSH options before `--` and the remote command after it.\n"
            "`-n` selects a session. For OpenSSH's `-n`, use `-o StdinNull=yes`."
        )
    elif target in ("bootstrap", "unbootstrap"):
        usage = "[--ssh-ip RANGES] [-- terraform-options]" if target == "bootstrap" else "-- terraform-options"
        if target == "bootstrap":
            parser.description = "Configure shared resources and AMIs. SSH access is only needed when building an image."
        parser.usage = (
            f"%(prog)s [ARGS='{usage}']\n"
            "Put Terraform options after `--`, e.g. `%(prog)s ARGS='-- -no-color'`."
        )
    elif target in ("up", "extend", "down", "sync", "status", "prepare-for-bootstrap", "check-quota", "list-machine-prices"):
        usage = "ARGS='[options] [-- ansible-playbook-options]'"
        if target == "down":
            usage = "[ARGS='(-n NAME | --all-sessions) [-- ansible-playbook-options]']"
            parser.description = "Without arguments, list benchmark sessions and ask before removing them. To remove an abandoned AMI builder, use --name."
        parser.usage = (
            f"%(prog)s {usage}\n"
            "Put project options before `--` and Ansible options after it, e.g. `-- -v`."
        )
    else:
        parser.error(f"unknown target {target}")
    if target in ("up", "extend", "down", "ssh", "sync", "status"):
        selectors = parser.add_mutually_exclusive_group() if target == "down" else parser
        selectors.add_argument(
            "-n", "--name", dest="session_name", action=StoreOnce, type=partial(session_name, existing=target != "up"),
            metavar="NAME", help="benchmark session name and instance hostname",
        )
        if target == "down":
            selectors.add_argument(
                "--all-sessions", action=StoreOnce, nargs=0, const=True,
                help="remove all benchmark sessions in this checkout without prompting",
            )
    if target == "up":
        parser.add_argument("-t", "--type", action=StoreOnce, type=instance_type, help="EC2 type for a new session")
        parser.add_argument(
            "-H", "--hours", action=StoreOnce, type=whole_hours,
            help=f"initial session length (1–{MAX_HOURS} hours, default 1)",
        )
        parser.add_argument(
            "-m", "--market", action=StoreOnce, choices=("spot", "on-demand"),
            help="Spot Instance (default) or On-Demand Instance",
        )
        parser.add_argument("-z", "--zone", action=StoreOnce, type=availability_zone, help="availability zone, e.g. us-east-2b")
    if target in ("up", "bootstrap"):
        parser.add_argument(
            "-s", "--ssh-ip", action=StoreOnce, type=ssh_ranges, metavar="RANGES",
            help="allow SSH from self-ip (default) or comma-separated CIDRs including an IPv4 range",
        )
    if target == "extend":
        parser.add_argument(
            "-H", "--additional-hours", action=StoreOnce, type=whole_hours, metavar="N",
            help=f"whole hours to add (1–{MAX_HOURS}, up to {MAX_HOURS} hours remaining)",
        )

    arguments = list(arguments)
    separator = arguments.index("--") if "--" in arguments else len(arguments)
    project_args, passthrough = arguments[:separator], arguments[separator + 1:]
    if target == "ssh":
        project_args, ssh_options = split_ssh_options(parser, project_args)
    options = vars(parser.parse_args(project_args))
    if target in ("up", "extend", "ssh", "sync") and "session_name" not in options:
        parser.error("pass --name NAME. Run `make status` to list sessions.")
    if target == "down" and arguments and not options:
        parser.error("pass --name NAME or --all-sessions. Run `make status` to list sessions.")
    if target == "extend" and int(options.get("additional_hours", "0")) not in range(1, MAX_HOURS + 1):
        parser.error(f"pass --additional-hours from 1 to {MAX_HOURS}")
    if target == "up" and "type" in options and "hours" in options and int(options["hours"]) > MAX_HOURS:
        parser.error(f"--hours must be from 1 to {MAX_HOURS} for a new session")
    if target == "ssh":
        return options, ssh_options, passthrough
    return options, passthrough


def resume_arguments(arguments):
    create_flags = ("--type", "--hours", "--market", "--zone")
    create_aliases = ("-t", "-H", "-m", "-z")
    resume = []
    remaining = iter(arguments)
    for argument in remaining:
        if argument == "--":
            resume.append(argument)
            resume.extend(remaining)
            break
        if argument in (*create_flags, *create_aliases):
            next(remaining)
        elif argument.partition("=")[0] not in create_flags and not argument.startswith(create_aliases):
            resume.append(argument)
    return resume
