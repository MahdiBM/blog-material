import json
import os
import re
import shlex

from ansible.utils.color import ANSIBLE_COLOR

HIG_INCREASED_CONTRAST = {
    "red": ("31", "233;21;45", "255;97;101"),
    "orange": ("33", "197;83;0", "255;160;86"),
    "yellow": ("33", "161;106;0", "254;223;67"),
    "green": ("32", "0;137;50", "74;217;104"),
    "mint": ("36", "0;133;117", "84;223;203"),
    "teal": ("36", "0;129;152", "59;221;236"),
    "cyan": ("36", "0;126;174", "109;217;255"),
    "blue": ("34", "30;110;244", "92;184;255"),
    "indigo": ("34", "86;74;222", "167;170;255"),
    "purple": ("35", "176;47;194", "234;141;255"),
    "pink": ("35", "231;18;77", "255;138;196"),
}

STYLES = {
    "heading": "purple",
    "command": "cyan",
    "progress": "indigo",
    "value": "blue",
    "success": "green",
    "price": "green",
    "additional": "mint",
    "limit": "yellow",
    "warning": "yellow",
    "error": "red",
}


def bench_palette(enabled, background=None):
    if enabled is None:
        return PALETTE
    if not enabled or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return {}
    if background in ("light", "dark"):
        palette = {
            name: f"38;2;{light if background == 'light' else dark}"
            for name, (_, light, dark) in HIG_INCREASED_CONTRAST.items()
        }
    else:
        palette = {name: native for name, (native, _, _) in HIG_INCREASED_CONTRAST.items()}
    palette.update({role: palette[color] for role, color in STYLES.items()})
    return palette


def terminal_palette():
    if "MACHINES_COLOR" in os.environ:
        return bench_palette(os.environ["MACHINES_COLOR"] == "true", os.environ.get("MACHINES_BACKGROUND"))
    background = None
    if os.environ.get("COLORTERM") in ("truecolor", "24bit"):
        index = os.environ.get("COLORFGBG", "").split(";")[-1]
        background = {"0": "dark", "8": "dark", "7": "light", "15": "light"}.get(index)
    return bench_palette(ANSIBLE_COLOR, background)


PALETTE = terminal_palette()


SESSION_TARGETS = ("up", "extend", "down", "ssh", "sync", "status")
OPTION_ALIASES = {
    "name": "-n",
    "type": "-t",
    "hours": "-H",
    "additional_hours": "-H",
    "market": "-m",
    "zone": "-z",
    "ssh_ip": "-s",
    "harden": "-S",
}


def option_position(options, name):
    flag = "--" + name.replace("_", "-")
    alias = OPTION_ALIASES.get(name)
    for index, argument in enumerate(options):
        if argument in (flag, alias):
            return index, ""
        if argument.startswith(flag + "="):
            return index, flag + "="
        if alias and argument.startswith(alias):
            return index, alias + ("=" if argument.startswith(alias + "=") else "")
    return None


def bench_command(target, **changes):
    parameters = {}
    original_arguments = None
    if os.environ.get("BENCH_MAKE_TARGET", target) == target:
        original_arguments = os.environ.get("BENCH_MAKE_ARGS")
        overrides = shlex.shlex(os.environ.get("BENCH_MAKE_OVERRIDES", ""), posix=True)
        overrides.whitespace_split = True
        overrides.quotes = overrides.commenters = ""
        for assignment in reversed(list(overrides)):
            key, _, value = assignment.partition("=")
            parameters[key.removesuffix(":")] = value.replace("$$", "$")
        if "ARGS" not in parameters and os.environ.get("ARGS"):
            parameters["ARGS"] = os.environ["ARGS"].replace("$", "$$")
    session_name = os.environ.get("BENCH_SESSION_NAME") if target in SESSION_TARGETS else None
    if changes or session_name or original_arguments is not None:
        options = json.loads(original_arguments) if original_arguments is not None else shlex.split(parameters.get("ARGS", ""))
        end = options.index("--") if "--" in options else len(options)
        project_args, passthrough = options[:end], options[end:]
        if session_name and option_position(project_args, "name") is None:
            changes = {"name": session_name, **changes}
        if changes:
            if target == "down" and "name" in changes and "--all-sessions" in project_args:
                project_args.remove("--all-sessions")
            for name, value in changes.items():
                if name == "harden" and "--no-harden" in project_args:
                    project_args[project_args.index("--no-harden")] = "--harden"
                match = option_position(project_args, name)
                if match is None:
                    project_args.extend(("--" + name.replace("_", "-"), str(value)))
                    continue
                index, prefix = match
                if prefix:
                    project_args[index] = f"{prefix}{value}"
                elif name == "harden" and (index + 1 == len(project_args) or project_args[index + 1].startswith("-")):
                    project_args.insert(index + 1, str(value))
                else:
                    project_args[index + 1] = str(value)
        if changes or (original_arguments is not None and options and "ARGS" not in parameters):
            args = shlex.join(project_args + passthrough)
            parameters["ARGS"] = args.replace("$", "$$") if original_arguments is not None else args
    arguments = [f"{shlex.quote(key)}={shlex.quote(str(value))}" for key, value in parameters.items()]
    return " ".join(["make", target, *arguments])


def bench_color(text, role):
    color = PALETTE.get(role)
    if not color or not text:
        return text
    return f"\033[1;{color}m{text}\033[0m"


def bench_heading(title):
    return bench_color(f"── {title} ".ljust(60, "─"), "heading")


def bench_ssh_ranges(text):
    return ",".join(bench_color(cidr, "error" if cidr.endswith("/0") else "value") for cidr in text.split(","))


MESSAGE_PREFIXES = {
    "WARNING:": "warning",
    "Error:": "error",
    "** ERROR:": "error",
    "** applied:": "success",
    "** not supported": "warning",
}


def bench_message(text):
    if not PALETTE or not isinstance(text, str):
        return text
    for prefix, role in MESSAGE_PREFIXES.items():
        if text.startswith(prefix):
            text = bench_color(prefix, role) + text[len(prefix):]
            break
    return re.sub(r"`[^`\n]+`", lambda match: bench_color(match[0], "command"), text)


class FilterModule:
    def filters(self):
        return {
            "bench_color": bench_color,
            "bench_command": bench_command,
            "bench_heading": bench_heading,
            "bench_message": bench_message,
            "bench_palette": bench_palette,
            "bench_ssh_ranges": bench_ssh_ranges,
        }
