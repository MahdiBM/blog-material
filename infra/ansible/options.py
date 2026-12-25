import ipaddress
import json
import os
import re
import sys
from pathlib import Path
from subprocess import PIPE, run

if __package__:
    from .playbooks.filter_plugins.terminal import INLINE_CODE, bench_message
else:
    from playbooks.filter_plugins.terminal import INLINE_CODE, bench_message


PARSER = Path(__file__).resolve().parents[1] / "scripts/parse-options.sh"
STDERR_COLORS = {"red": "\033[1;31m", "yellow": "\033[1;33m", "blue": "\033[1;34m", "cyan": "\033[1;36m"}


def stderr_text(text, color=None):
    if not sys.stderr.isatty() or os.environ.get("TERM", "dumb") == "dumb":
        return text
    if os.environ.get("NO_COLOR") or os.environ.get("PYTHON_COLORS") == "0":
        return text
    style = STDERR_COLORS[color] if color else ""
    reset = "\033[0m"
    text = INLINE_CODE.sub(STDERR_COLORS["cyan"] + r"\1" + (style or reset), text)
    return f"{style}{text}{reset}" if style else text


def valid_session_name(name, *, existing=False):
    if not existing and (".-" in name or "-." in name):
        return False
    return ".." not in name and re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,30}[a-z0-9])?", name) is not None


def ssh_ranges(value):
    if value == "self-ip":
        return value
    networks = []
    for cidr in value.split(","):
        address, _, prefix = cidr.partition("/")
        if not re.fullmatch(r"[0-9A-Fa-f:.]+", address) or not re.fullmatch(r"0|[1-9][0-9]{0,2}", prefix):
            raise ValueError("expected self-ip or comma-separated IPv4 and IPv6 CIDRs")
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError as error:
            raise ValueError(f"invalid CIDR: {cidr}") from error
    if not any(network.version == 4 for network in networks):
        raise ValueError("include at least one IPv4 CIDR")
    return ",".join(map(str, networks))


def option_error(target, message):
    result = run([PARSER, "usage", target], stdout=PIPE, text=True, check=True)
    usage, _, guidance = result.stdout.partition("\n")
    diagnostic = stderr_text(f"error: {message}", "red")
    print(f"{stderr_text(usage, 'cyan')}\n{stderr_text(guidance)}make {target}: {diagnostic}", file=sys.stderr)
    raise SystemExit(2)


def parsed_arguments(target, arguments):
    result = run([PARSER, "parse", target, *arguments], capture_output=True, text=True, errors="surrogateescape")
    if result.returncode == 2:
        option_error(target, result.stderr.rstrip("\n"))
    if result.returncode:
        print(result.stderr, file=sys.stderr, end="")
        result.check_returncode()
    parsed = json.loads(result.stdout)
    if "help" in parsed:
        print(bench_message(parsed["help"]), end="")
        raise SystemExit(0)
    return parsed


def parse_options(target, arguments):
    arguments = list(arguments)
    parsed = parsed_arguments(target, arguments)
    options = parsed["options"]
    if "session_name" in options and not valid_session_name(options["session_name"], existing=target != "up"):
        option_error(target, "argument -n/--name: expected 1–32 lowercase ASCII letters, digits, hyphens or dots. "
                     "Each part separated by dots must start and end with a letter or digit")
    if "ssh_ip" in options:
        try:
            options["ssh_ip"] = ssh_ranges(options["ssh_ip"])
        except ValueError as error:
            option_error(target, f"argument -s/--ssh-ip: {error}")
    native = arguments[parsed["native_start"]:]
    if target == "ssh":
        return options, [arguments[index] for index in parsed["ssh_indices"]], native
    return options, native


def resume_arguments(arguments):
    arguments = list(arguments)
    parsed = parsed_arguments("up", arguments)
    return parsed["resume"] + arguments[parsed["native_start"]:]
