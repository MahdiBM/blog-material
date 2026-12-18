import json
import re
from contextlib import suppress
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from math import inf
from pathlib import Path
from subprocess import CalledProcessError, check_output
from tempfile import TemporaryDirectory
from time import time

PROCESSOR_COLORS = {"intel": "purple", "amd": "orange"}
GENERATION_COLORS = ("red", "teal", "yellow", "purple", "green", "mint", "orange", "blue", "pink", "indigo")

SPOT_ADVISOR_URL = "https://spot-bid-advisor.s3.amazonaws.com/spot-advisor-data.json"
SPOT_ADVISOR_CACHE = Path(__file__).resolve().parents[2] / ".ansible" / "spot-advisor.json"

PMU_RUNBOOK = (
    "https://raw.githubusercontent.com/aws/aws-graviton-getting-started/main/perfrunbook/debug_hw_perf.md"
)
PMU_CACHE = Path(__file__).resolve().parents[2] / ".ansible" / "full-counter-sizes"
PMU_SIZE = re.compile(r"(?:\*|[a-z]+)\d+[a-z0-9-]*\.[a-z0-9-]+")
BUNDLED_COUNTER_SIZES = frozenset("""
    *9g.12xlarge *9g.24xlarge *9g.48xlarge
    *8a.24xlarge *8a.48xlarge *8i.48xlarge *8g.24xlarge *8g.48xlarge
    *7a.24xlarge *7a.48xlarge *7g.16xlarge *7i.24xlarge *7i.48xlarge
    *6a.24xlarge *6a.48xlarge *6g.16xlarge *6i.16xlarge *6i.32xlarge
    c5.9xlarge *5.12xlarge
    """.split())


def parse_spot_interruptions(raw, region):
    data = json.loads(raw)
    labels = {
        entry["index"]: entry["label"]
        for entry in data["ranges"]
        if re.fullmatch(r"[<>]?[0-9]+(?:-[0-9]+)?%", entry["label"])
    }
    instances = data["spot_advisor"].get(region, {}).get("Linux", {})
    return {name: labels[record["r"]] for name, record in instances.items() if record.get("r") in labels}


def spot_interruptions(region):
    with suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
        if time() - SPOT_ADVISOR_CACHE.stat().st_mtime < 24 * 60 * 60:
            return parse_spot_interruptions(SPOT_ADVISOR_CACHE.read_bytes(), region)

    try:
        raw = check_output(["curl", "--disable", "--fail", "--silent", "--max-time", "4", SPOT_ADVISOR_URL])
        rates = parse_spot_interruptions(raw, region)
    except (OSError, CalledProcessError, ValueError, KeyError, TypeError, AttributeError):
        return {}

    if rates:
        with suppress(OSError), TemporaryDirectory(dir=SPOT_ADVISOR_CACHE.parent) as directory:
            updated = Path(directory) / SPOT_ADVISOR_CACHE.name
            updated.write_bytes(raw)
            updated.replace(SPOT_ADVISOR_CACHE)
    return rates


def parse_counter_sizes(runbook):
    _, _, table = runbook.partition("Sizes with Full PMU Event Support")
    sizes = set()
    for row in table.splitlines()[2:]:
        if not row.strip():
            break
        columns = [cell.strip() for cell in row.strip().strip("|").split("|")]
        if len(columns) != 3:
            return set()
        family, entries, _ = columns
        for entry in entries.split(","):
            size = entry.strip()
            name = size if "." in size else f"{family}.{size}"
            if not PMU_SIZE.fullmatch(name):
                return set()
            sizes.add(name)
    return sizes


def full_counter_sizes():
    sizes = BUNDLED_COUNTER_SIZES
    with suppress(OSError, UnicodeError):
        cached = set(PMU_CACHE.read_text().split())
        if cached and all(PMU_SIZE.fullmatch(name) for name in cached):
            sizes = cached
            if time() - PMU_CACHE.stat().st_mtime < 24 * 60 * 60:
                return sizes

    with suppress(OSError, CalledProcessError, UnicodeError):
        runbook = check_output(
            ["curl", "--disable", "--fail", "--silent", "--location", "--max-time", "3", PMU_RUNBOOK],
            encoding="utf-8",
        )
        sizes = parse_counter_sizes(runbook) or sizes

    with suppress(OSError), TemporaryDirectory(dir=PMU_CACHE.parent) as directory:
        updated = Path(directory) / PMU_CACHE.name
        updated.write_text("\n".join(sorted(sizes)) + "\n")
        updated.replace(PMU_CACHE)
    return sizes


def has_full_pmu(name, metal, sizes):
    return metal or name in sizes or re.sub(r"^[a-z]+(?=\d)", "*", name) in sizes


def bench_usd(hourly_price, hours=1, *, maximum=False):
    amount = Decimal(str(hourly_price)) * int(hours)
    rounding = ROUND_CEILING if maximum else ROUND_HALF_UP
    return format(amount.quantize(Decimal("0.0001"), rounding=rounding), "f")


def bench_launch_error_code(stderr):
    errors = re.split(r"^Error:", stderr, flags=re.MULTILINE)
    if len(errors) != 2:
        return ""
    match = re.search(r"\bRunInstances,.*?\bapi error (?:Server\.|Client\.)?(\w+):", errors[1], re.DOTALL)
    return match[1] if match else ""


def bench_machine_zones(offerings, subnets):
    default_zones = set(json.loads(subnets))
    zones = {}
    for offering in json.loads(offerings):
        name, zone = offering.split("/", 1)
        locations = zones.setdefault(name, set())
        if zone in default_zones:
            locations.add(zone)
    return {name: sorted(locations) for name, locations in zones.items()}


def bench_spot_offers(zones, spot_prices):
    cheapest = {}
    for offer in json.loads(spot_prices):
        name, zone = offer["type"], offer["zone"]
        if zone not in zones.get(name, ()):
            continue
        try:
            price = Decimal(str(offer["price"]))
        except InvalidOperation:
            continue
        if not price.is_finite() or price <= 0:
            continue
        prices = cheapest.setdefault(name, {})
        if zone not in prices or price < prices[zone]:
            prices[zone] = price

    return {
        name: [
            {"zone": zone, "price": format(price, "f")}
            for zone, price in sorted(prices.items(), key=lambda item: (item[1], item[0]))
        ]
        for name, prices in cheapest.items()
    }


def on_demand_products(raw):
    products = {}
    for entry in json.loads(raw)["PriceList"]:
        product = json.loads(entry)
        attributes = product["product"]["attributes"]
        name = attributes["instanceType"]
        rates = [
            Decimal(dimension["pricePerUnit"]["USD"])
            for term in product.get("terms", {}).get("OnDemand", {}).values()
            for dimension in term["priceDimensions"].values()
            if "USD" in dimension["pricePerUnit"]
        ]
        price = rates[0] if name not in products and len(rates) == 1 and rates[0] > 0 else None
        products[name] = (price, attributes.get("physicalProcessor") or "-")
    return products


def instance_generation(name):
    match = re.match(r"[a-z]+(\d+)", name)
    return int(match[1]) if match else 0


def highlight(text, style, *, bold=False):
    if not style:
        return text
    return f"\033[{'1;' if bold else ''}{style}m{text}\033[0m"


def machine_name(name, palette):
    generation = instance_generation(name)
    if not generation:
        return name
    color = GENERATION_COLORS[(generation - 1) % len(GENERATION_COLORS)]
    return highlight(name, palette.get(color))


def launch_command(name, palette):
    command = palette.get("command")
    family = name.split(".", 1)[0]
    prefix = highlight(f"  make up ARGS='--name instance-{family} --type ", command, bold=True)
    suffix = highlight(" --hours 1 --market spot'", command, bold=True)
    return prefix + machine_name(name, palette) + suffix


def processor_colors(arch, cpu):
    arch_color = "cyan" if arch == "arm64" else "purple"
    vendor = re.search(r"\b(intel|amd)\b", cpu, re.IGNORECASE)
    cpu_color = PROCESSOR_COLORS[vendor[0].lower()] if vendor else arch_color
    return arch_color, cpu_color


def machine_architecture(spec):
    return next((arch for arch in ("arm64", "x86_64") if arch in spec["architectures"]), None)


def valid_hardware(spec):
    return (
        isinstance(spec.get("type"), str) and isinstance(spec.get("architectures"), list) and machine_architecture(spec)
        and isinstance(spec.get("metal"), bool) and isinstance(spec.get("vcpus"), int) and isinstance(spec.get("memory"), int)
        and isinstance(spec.get("processor", "-"), str)
    )


def bench_saved_hardware(filename, instance_type):
    path = Path(filename)
    with suppress(OSError, ValueError, AttributeError, TypeError):
        if not path.is_symlink():
            spec = json.loads(path.read_bytes())
            if spec.get("type") == instance_type and valid_hardware(spec):
                return {instance_type: spec}
    return {}


def bench_instance_hardware(descriptions, pricing):
    products = {}
    with suppress(KeyError, ValueError, TypeError, AttributeError, InvalidOperation):
        products = on_demand_products(pricing)
    specs = {}
    with suppress(KeyError, ValueError, TypeError, AttributeError):
        for spec in json.loads(descriptions):
            if valid_hardware(spec):
                name = spec["type"]
                specs[name] = {**spec, "processor": products.get(name, (None, "-"))[1]}
    return specs


def bench_session_hardware(spec, palette):
    if not spec:
        return "Hardware details unavailable."
    arch = machine_architecture(spec)
    cpu = spec.get("processor") or "-"
    arch_color, cpu_color = processor_colors(arch, cpu)
    vcpus = spec["vcpus"]
    full = has_full_pmu(spec["type"], spec["metal"], set() if spec["metal"] else full_counter_sizes())
    return " · ".join((
        highlight(cpu, palette.get(cpu_color)) if cpu != "-" else "Processor unavailable",
        highlight(arch, palette.get(arch_color)),
        highlight(f"{vcpus} vCPU{'s' if vcpus != 1 else ''}", palette.get("value")),
        highlight(f"{spec['memory'] / 1024:g} GiB RAM", palette.get("value")),
        "PMU: " + (highlight("full", palette.get("yellow"), bold=True) if full else "full support unconfirmed"),
    ))


def format_row(row, width, palette):
    name, arch, spot, interrupted, pmu, cpu, vcpus, memory, price = row
    machine = machine_name(f"{name:<20}", palette)
    arch_color, cpu_color = processor_colors(arch, cpu)
    architecture = highlight(f"{arch:<6}", palette.get(arch_color))
    processor = highlight(f"{cpu:<{width}}", palette.get(cpu_color) if cpu != "-" else None)
    capacity = highlight(f"{vcpus:>5} {memory:>7}", palette.get("value"))
    spot_price = highlight(f"{spot:>9}", palette.get("price") if spot != "-" else None)
    history = highlight(f"{interrupted:>11}", palette.get("warning") if interrupted.startswith(">") else None)
    counters = highlight(f"{pmu:<4}", palette.get("yellow") if pmu == "full" else None, bold=True)
    on_demand = highlight(f"{price:>10}", palette.get("limit") if price != "-" else None)
    return (
        f"{machine} {architecture} {spot_price} {history}  {counters}  {processor} "
        f"{capacity} {on_demand}"
    )


def benchmark_machines(descriptions, zones, spot_prices, pricing, region, options):
    offers = bench_spot_offers(zones, spot_prices)
    products = on_demand_products(pricing)
    prefixes = tuple(options["family"].split(",")) if options["family"] else ()
    min_gen = int(options["min_gen"] or 0)
    max_gen = int(options["max_gen"]) if options["max_gen"] else inf
    min_cpu = int(options["min_cpu"] or 0)
    max_cpu = int(options["max_cpu"]) if options["max_cpu"] else inf
    counter_sizes = set() if options["bare_metal"] else full_counter_sizes()
    interruptions = spot_interruptions(region)
    rows, trials, metals = [], [], []
    cpu_width = len("Processor")
    for spec in json.loads(descriptions):
        name = spec["type"]
        if name not in zones or (prefixes and not name.startswith(prefixes)):
            continue
        generation = instance_generation(name)
        if options["max_gen"] and not generation:
            continue
        if not min_gen <= generation <= max_gen:
            continue
        if not min_cpu <= spec["vcpus"] <= max_cpu:
            continue
        arch = machine_architecture(spec)
        if not arch or (options["arch"] and options["arch"] != arch):
            continue
        full = has_full_pmu(name, spec["metal"], counter_sizes)
        if (options["bare_metal"] and not spec["metal"]) or (options["pmu"] and not full):
            continue

        price, cpu = products.get(name, (None, "-"))
        spot = Decimal(offers[name][0]["price"]) if spec["spot"] and name in offers else None
        if full and spot and price:
            trials.append((spot, name))
            if spec["metal"]:
                metals.append((spot, name))

        cpu_width = max(cpu_width, len(cpu))
        row = (
            name,
            arch,
            f"${bench_usd(spot)}" if spot else "-",
            interruptions.get(name, "-") if spec["spot"] else "-",
            "full" if full else "-",
            cpu,
            spec["vcpus"],
            f"{spec['memory'] / 1024:g}",
            f"${bench_usd(price)}" if price else "-",
        )
        rows.append((spot or inf, price or inf, row))

    if not rows:
        return f"No instance types in {region} match the filters. `make list-machines ARGS=--help` lists the available filters."

    palette = options["palette"]
    location = highlight(region, palette.get("value"), bold=True)
    help_command = highlight("./infra/list-machines.sh --help", palette.get("command"), bold=True)
    type_label = "type" if len(rows) == 1 else "types"
    lines = [f"{location} · {len(rows)} Linux {type_label} · USD/hour per instance · {help_command}"]
    if trials:
        trial_price, trial = min(trials)
        offer = highlight(f"${bench_usd(trial_price)}/h", palette.get("price"))
        lines.append(f"Cheapest Spot Instance with full CPU counters ({offer})")
        lines.append(launch_command(trial, palette))
        if metals and min(metals)[1] != trial:
            metal_price, metal = min(metals)
            offer = highlight(f"${bench_usd(metal_price)}/h", palette.get("price"))
            lines.append(f"Cheapest bare-metal Spot Instance ({offer})")
            lines.append(launch_command(metal, palette))
    else:
        lines.append("No matching instance type has full counters and both prices. You can broaden the filters or try again later.")
    lines.extend(("", options["table_heading"]))
    lines.append(f"Interrupted = share of each type's Linux Spot Instances interrupted in {region} over the last 30 days (- = unavailable).")
    header = ("TYPE", "Arch", "Spot", "Interrupted", "PMU", "Processor", "vCPUs", "RAM GiB", "On-Demand")
    headings = format_row(header, cpu_width, {})
    lines.append(highlight(headings, palette.get("heading"), bold=True))
    lines.extend(format_row(row, cpu_width, palette) for _, _, row in sorted(rows))
    return "\n".join(lines)


def bench_standard_usage(instances, pattern):
    usage = {"spot": 0, "on-demand": 0}
    if instances is None:
        return dict.fromkeys(usage)
    for instance in instances:
        if instance["state"] not in ("running", "pending") or not re.match(pattern, instance["type"]):
            continue
        market = instance.get("market") or "on-demand"
        if market in usage and usage[market] is not None:
            cores, threads = instance.get("cores"), instance.get("threads")
            if cores and threads:
                usage[market] += cores * threads
            else:
                usage[market] = None
    return usage


def bench_session_table(sessions, instances, prices, now, palette, *, cost_heading, hardware=None):
    states = {item["id"]: item["state"] for item in instances or []}
    zones = {}
    for session in sessions.values():
        if session.get("market") == "spot" and session.get("availability_zone"):
            zones.setdefault(session.get("instance_type"), set()).add(session["availability_zone"])
    offers = bench_spot_offers(zones, prices)
    rates = {(kind, offer["zone"]): Decimal(offer["price"]) for kind, entries in offers.items() for offer in entries}
    rows = [("SESSION NAME", "TYPE", "MARKET", "ZONE", "STATE", "TIME LEFT", "EST./H", "MAX/H")]
    estimated = maximum = Decimal(0)
    missing_estimate = missing_maximum = False
    for name, session in sessions.items():
        kind, zone = session.get("instance_type", "-"), session.get("availability_zone", "-")
        market = session.get("market", "-")
        state = states.get(session.get("instance_id"), "unknown" if instances is None else "not found")
        if not session.get("instance_id"):
            state = "starting" if session.get("busy") else "incomplete"
        if session.get("invalid"):
            state = "invalid state"
        estimate = limit = remaining = "-"
        if state in ("running", "pending") and session.get("hourly_price_usd") and session.get("deadline_unix"):
            seconds = int(session["deadline_unix"]) - now
            hours, remainder = divmod(seconds, 3600)
            remaining = f"{hours:02}:{remainder // 60:02}:{remainder % 60:02}" if seconds > 0 else "passed"
            cap = Decimal(str(session["hourly_price_usd"]))
            rate = rates.get((kind, zone)) if market == "spot" else cap
            maximum += cap
            limit = "$" + bench_usd(cap, maximum=True)
            if rate is not None:
                estimated += rate
                estimate = "$" + bench_usd(rate)
            else:
                missing_estimate = True
        elif state not in ("terminated", "stopped"):
            missing_estimate = missing_maximum = True
        rows.append((name, kind, market.title(), zone, state, remaining, estimate, limit))

    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = []
    for index, row in enumerate(rows):
        state_color = "success" if row[4] == "running" else "warning"
        styles = ("value", None, None, None, state_color, "error" if row[5] == "passed" else "limit", "price", "limit")
        cells = []
        for column, value in enumerate(row):
            cell = value.rjust(widths[column]) if column >= 5 else value.ljust(widths[column])
            cells.append(highlight(cell, palette.get(styles[column] if index else "heading"), bold=index == 0))
        lines.append("  ".join(cells))
        if index and sessions[row[0]].get("instance_id") and row[1] != "-":
            lines.append("  " + bench_session_hardware((hardware or {}).get(row[1]), palette))
    if not sessions:
        lines.append("No sessions recorded in this checkout. `make list-machines` shows available instance types.")
    else:
        total = "unavailable" if missing_estimate else "$" + bench_usd(estimated)
        cap = "unavailable" if missing_maximum else "$" + bench_usd(maximum, maximum=True)
        total = highlight(total, palette.get("warning" if missing_estimate else "price"), bold=True)
        cap = highlight(cap, palette.get("limit"), bold=True)
        lines.extend(("", cost_heading))
        lines.append(f"  Estimated {total} · Maximum {cap}")
        lines.append("For details, run `make status ARGS='-n <name>'`.")
    return "\n".join(lines)


class FilterModule:
    def filters(self):
        return {
            "bench_saved_hardware": bench_saved_hardware,
            "bench_instance_hardware": bench_instance_hardware,
            "bench_session_hardware": bench_session_hardware,
            "bench_session_table": bench_session_table,
            "bench_standard_usage": bench_standard_usage,
            "bench_launch_error_code": bench_launch_error_code,
            "bench_machine_zones": bench_machine_zones,
            "bench_spot_offers": bench_spot_offers,
            "bench_usd": bench_usd,
            "benchmark_machines": benchmark_machines,
            "spot_interruptions": spot_interruptions,
        }
