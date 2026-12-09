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
    "command": "cyan",
    "progress": "cyan",
    "value": "cyan",
    "success": "green",
    "price": "green",
    "limit": "yellow",
    "warning": "yellow",
    "error": "red",
}


def bench_palette(enabled, background):
    if not enabled or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return {}
    if background not in ("light", "dark"):
        return {name: native for name, (native, _, _) in HIG_INCREASED_CONTRAST.items()}
    return {
        name: f"38;2;{light if background == 'light' else dark}"
        for name, (_, light, dark) in HIG_INCREASED_CONTRAST.items()
    }


def terminal_palette():
    if "MACHINES_COLOR" in os.environ:
        return bench_palette(os.environ["MACHINES_COLOR"] == "true", os.environ.get("MACHINES_BACKGROUND"))
    background = None
    if os.environ.get("COLORTERM") in ("truecolor", "24bit"):
        index = os.environ.get("COLORFGBG", "").split(";")[-1]
        background = {"0": "dark", "8": "dark", "7": "light", "15": "light"}.get(index)
    return bench_palette(ANSIBLE_COLOR, background)


PALETTE = terminal_palette()


def bench_command(target, **changes):
    parameters = {}
    if os.environ.get("BENCH_MAKE_TARGET", target) == target:
        overrides = shlex.shlex(os.environ.get("BENCH_MAKE_OVERRIDES", ""), posix=True)
        overrides.whitespace_split = True
        overrides.quotes = overrides.commenters = ""
        for assignment in reversed(list(overrides)):
            key, _, value = assignment.partition("=")
            parameters[key.removesuffix(":")] = value.replace("$$", "$")
        if "ARGS" not in parameters and os.environ.get("ARGS"):
            parameters["ARGS"] = os.environ["ARGS"].replace("$", "$$")
    if changes:
        options = shlex.split(parameters.get("ARGS", ""))
        for name, value in changes.items():
            flag = "--" + name.replace("_", "-")
            end = options.index("--") if "--" in options else len(options)
            for index in reversed(range(end)):
                if options[index] == flag:
                    options[index + 1] = str(value)
                    break
                if options[index].startswith(flag + "="):
                    options[index] = f"{flag}={value}"
                    break
            else:
                options[end:end] = [flag, str(value)]
        parameters["ARGS"] = shlex.join(options)
    arguments = [f"{shlex.quote(key)}={shlex.quote(str(value))}" for key, value in parameters.items()]
    return " ".join(["make", target, *arguments])


def bench_color(text, role):
    color = PALETTE.get(STYLES[role]) if role else None
    if not color or not text:
        return text
    return f"\033[1;{color}m{text}\033[0m"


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
    return re.sub(r"`(?:make |\./infra/list-machines\.sh )[^`\n]+`", lambda match: bench_color(match[0], "command"), text)


class FilterModule:
    def filters(self):
        return {
            "bench_color": bench_color,
            "bench_command": bench_command,
            "bench_message": bench_message,
            "bench_palette": bench_palette,
            "bench_ssh_ranges": bench_ssh_ranges,
        }
