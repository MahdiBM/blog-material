import argparse
import json
import os
import sys


def main():
    target, *arguments = sys.argv[1:]
    parser = argparse.ArgumentParser(
        prog=f"make {target}",
        usage="%(prog)s ARGS='[options]'",
        allow_abbrev=False,
        argument_default=argparse.SUPPRESS,
        epilog="Other arguments and everything after -- pass through to ansible-playbook.",
    )
    if target == "up":
        parser.add_argument("--type", help="EC2 instance type, required for a new instance")
        parser.add_argument("--hours", help="session length in hours (1–12, default 2)")
        parser.add_argument("--market", choices=("spot", "on-demand"), help="Spot Instance (default) or On-Demand Instance")
        parser.add_argument("--zone", help="availability zone, e.g. us-east-2b")
        parser.add_argument("--ssh-ip", metavar="RANGES", help="self-ip or comma-separated CIDRs")
        parser.add_argument(
            "--harden", nargs="?", const="yes", type=str.lower, choices=("yes", "no", "true", "false"),
            help="apply OS and SSH hardening (case-insensitive, off by default)",
        )
        parser.add_argument("--no-harden", dest="harden", action="store_const", const="no", help="skip hardening")
    elif target == "extend":
        parser.add_argument(
            "--additional-hours", metavar="N", help="whole hours to add (required, up to 12 hours remaining)"
        )
    else:
        parser.error("expected up or extend")

    options, ansible_args = parser.parse_known_args(arguments)
    if "--" in ansible_args:
        ansible_args.remove("--")
    for name, value in vars(options).items():
        if value == "":
            parser.error(f"--{name.replace('_', '-')} requires a value")

    variables = {"bench_options": vars(options)}
    if target == "up":
        variables["interactive"] = sys.stdin.isatty()
    command = ["ansible-playbook", f"playbooks/{target}.yml", "-e", json.dumps(variables), *ansible_args]
    os.execvp(command[0], command)


if __name__ == "__main__":
    main()
