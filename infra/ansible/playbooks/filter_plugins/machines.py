import json
import re
from calendar import monthrange
from contextlib import suppress
from datetime import UTC, datetime, timedelta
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


def rounded_usd(amount, *, maximum=False):
    rounding = ROUND_CEILING if maximum else ROUND_HALF_UP
    return amount.quantize(Decimal("0.0001"), rounding=rounding)


def bench_usd(hourly_price, hours=1, *, maximum=False):
    return format(rounded_usd(Decimal(str(hourly_price)) * int(hours), maximum=maximum), "f")


def bench_duration(minutes):
    hours, remainder = divmod(minutes, 60)
    if not hours:
        return f"{remainder} min"
    return f"{hours} h {remainder} min" if remainder else f"{hours} h"


def positive_price(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(value)):
        return None
    price = Decimal(str(value))
    return price if price > 0 else None


def combined_price(first, second):
    return first + second if first is not None and second is not None else None


def hourly_price(price, *, approximate=False, maximum=False):
    if price is None:
        return "unavailable"
    return f"{'~' if approximate else ''}${bench_usd(price, maximum=maximum)}/h"


def additional_prices(session, start, minutes=None):
    prices = session.get("additional_prices") or {}
    ipv4 = positive_price(prices.get("ipv4_hourly_usd"))
    disk = positive_price(prices.get("disk_hourly_usd"))
    gp3 = positive_price(prices.get("gp3_monthly_usd_per_gib"))
    size = session.get("root_volume_size_gib")
    if minutes is None:
        if gp3 and size:
            disk = gp3 * size / (24 * monthrange(start.year, start.month)[1])
        return disk, ipv4

    if ipv4:
        ipv4 = ipv4 * minutes / 60
    if not gp3 or not size:
        return disk * minutes / 60 if disk else None, ipv4

    end = start + timedelta(minutes=minutes)
    disk = Decimal(0)
    while start < end:
        days = monthrange(start.year, start.month)[1]
        next_month = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=days)
        stop = min(end, next_month)
        disk += gp3 * size * int((stop - start).total_seconds()) / (days * 86400)
        start = stop
    return disk, ipv4


def cost(price, *, maximum=False):
    return "unavailable" if price is None else "$" + bench_usd(price, maximum=maximum)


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


def on_demand_price(product, unit=None):
    rates = [
        dimension["pricePerUnit"]["USD"]
        for term in product.get("terms", {}).get("OnDemand", {}).values()
        for dimension in term["priceDimensions"].values()
        if "USD" in dimension["pricePerUnit"] and (unit is None or dimension["unit"] == unit)
    ]
    return positive_price(rates[0]) if len(rates) == 1 else None


def regional_price(raw, usage, unit):
    with suppress(KeyError, ValueError, TypeError, AttributeError):
        products = (json.loads(entry) for entry in json.loads(raw)["PriceList"])
        product, = (item for item in products if item["product"]["attributes"]["usagetype"].rsplit("-", 1)[-1] == usage)
        return on_demand_price(product, unit)
    return None


def bench_additional_prices(products):
    gp3 = regional_price(products.get("AmazonEC2"), "EBS:VolumeUsage.gp3", "GB-Mo")
    ipv4 = regional_price(products.get("AmazonVPC"), "PublicIPv4:InUseAddress", "Hrs")
    return {
        "gp3_monthly_usd_per_gib": format(gp3, "f") if gp3 else None,
        "ipv4_hourly_usd": format(ipv4, "f") if ipv4 else None,
    }


def bench_price_services(sessions, instances=None):
    states = {item["id"]: item["state"] for item in instances or []}
    services = set()
    for session in sessions:
        state = states.get(session.get("instance_id")) if instances is not None else session.get("state", "running")
        if state not in ("running", "pending", "stopped"):
            continue
        prices = session.get("additional_prices") or {}
        if session.get("root_volume_size_gib") and not positive_price(prices.get("gp3_monthly_usd_per_gib")):
            services.add("AmazonEC2")
        if state != "stopped" and not positive_price(prices.get("ipv4_hourly_usd")):
            services.add("AmazonVPC")
    return sorted(services)


def bench_priced_session(session, regional_prices):
    saved = session.get("additional_prices") or {}
    prices = {**regional_prices, **{key: value for key, value in saved.items() if positive_price(value)}}
    return {**session, "additional_prices": prices}


def on_demand_products(raw):
    products = {}
    for entry in json.loads(raw)["PriceList"]:
        product = json.loads(entry)
        attributes = product["product"]["attributes"]
        name = attributes["instanceType"]
        price = on_demand_price(product) if name not in products else None
        products[name] = (price, attributes.get("physicalProcessor") or "-")
    return products


def bench_image_rates(builders, pricing, regional, snapshots):
    snapshot = regional_price(snapshots, "EBS:SnapshotUsage", "GB-Mo")
    rates = {"builders": {}, "snapshot": str(snapshot) if snapshot else None, **regional}
    products = on_demand_products(pricing) if builders else {}
    for arch, kind in builders.items():
        price = products.get(kind, (None,))[0]
        if not price:
            raise ValueError(f"Missing or ambiguous On-Demand price for {kind}.")
        rates["builders"][arch] = {"instance_type": kind, "hourly_price_usd": str(price)}
    return rates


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
    suffix = highlight(" --market spot'", command, bold=True)
    return prefix + machine_name(name, palette) + suffix


def architecture_color(arch):
    return "cyan" if arch == "arm64" else "purple"


def processor_colors(arch, cpu):
    arch_color = architecture_color(arch)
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


def hourly_costs(session, state, spot_price, now):
    if state == "terminated":
        return Decimal(0), Decimal(0), Decimal(0)
    if state not in ("running", "pending", "stopped"):
        return None, None, None
    disk, ipv4 = additional_prices(session, now)
    if state == "stopped":
        return disk, disk, disk
    on_demand = positive_price(session.get("hourly_price_usd"))
    rate = spot_price if session.get("market") == "spot" else on_demand
    extra = combined_price(disk, ipv4)
    return combined_price(rate, extra), combined_price(on_demand, extra), extra


def session_cost_rows(session, start, minutes, rate, on_demand):
    extra = combined_price(*additional_prices(session, start, minutes))

    def amounts(price, *, maximum=False):
        instance = rounded_usd(price * minutes / 60, maximum=maximum) if price is not None else None
        additional = rounded_usd(extra, maximum=maximum) if extra is not None else None
        total = combined_price(instance, additional)
        return tuple("unavailable" if amount is None else f"${amount:f}" for amount in (instance, additional, total))

    return amounts(rate), amounts(on_demand, maximum=True)


def bench_session_costs(session, current_spot, palette, added_minutes=None):
    minutes = session["minutes"]
    spot = session["market"] == "spot"
    on_demand = positive_price(session["hourly_price_usd"])
    rate = positive_price(session.get("spot_hourly_price_usd", current_spot)) if spot else on_demand
    now = datetime.now(UTC).replace(microsecond=0)
    state = session.get("state")
    size = session.get("root_volume_size_gib")
    disk_label = f"{size} GiB gp3 disk" if size else "gp3 disk"
    current = ""
    if state:
        estimate, maximum, _ = hourly_costs(session, state, rate, now)
        if state == "stopped":
            current = f"{disk_label} only · {hourly_price(estimate, approximate=True)}"
        elif state == "terminated":
            current = "Terminated · $0.0000/h"
        elif state in ("running", "pending"):
            current = f"Estimated {hourly_price(estimate)} · Maximum {hourly_price(maximum, maximum=True)}"
            if state == "pending":
                current += " (once running)"
        else:
            current = "Current hourly cost unavailable."
        if state not in ("running", "pending"):
            return {"current": current, "table": "", "alert": ""}

    start = now
    if session.get("deadline_unix"):
        start = datetime.fromtimestamp(int(session["deadline_unix"]), UTC) - timedelta(minutes=minutes)
    estimate_row, maximum_row = session_cost_rows(session, start, minutes, rate, on_demand)
    rows = [
        ("", "Instance", "Disk + IPv4", "Total"),
        ("Estimated", *estimate_row),
        ("Maximum", *maximum_row),
    ]
    widths = [max(map(len, column)) for column in zip(*rows)]
    lines, alert = [], []
    for (label, instance, additional, total), style in zip(rows, ("heading", "price", "limit")):
        cells = [label.ljust(widths[0])]
        for value, width, color in zip((instance, additional, total), widths[1:], (style, "additional", style)):
            color = "warning" if value == "unavailable" else color
            cells.append(highlight(value.rjust(width), palette.get(color), bold=True))
        lines.append("  " + "    ".join(cells))
        if label:
            alert.append(f"{label} {total} (instance {instance}, disk + public IPv4 {additional})")

    lines.append("")
    if spot:
        zone = session["availability_zone"]
        lines.append(f"  Spot          {hourly_price(rate)}   {zone}")
        alert.append(f"Spot price when scheduled in {zone}: {hourly_price(rate)}")
    on_demand_rate = hourly_price(on_demand, maximum=spot)
    lines.append(f"  On-Demand     {on_demand_rate}")
    alert.append(f"On-Demand price: {on_demand_rate}")
    disk, ipv4 = additional_prices(session, now)
    details = f"{disk_label} {hourly_price(disk, approximate=True)} · Public IPv4 {hourly_price(ipv4)}"
    lines.append("  " + highlight(details, palette.get("additional" if disk and ipv4 else "warning"), bold=True))
    alert.append(details)
    if added_minutes is not None:
        added_start = start + timedelta(minutes=minutes - added_minutes)
        estimate, maximum = (row[-1] for row in session_cost_rows(session, added_start, added_minutes, rate, on_demand))
        added_estimate = highlight(estimate, palette.get("warning" if estimate == "unavailable" else "price"), bold=True)
        added_maximum = highlight(maximum, palette.get("warning" if maximum == "unavailable" else "limit"), bold=True)
        lines.append(f"  Extension ({bench_duration(added_minutes)}) · Estimated {added_estimate} · Maximum {added_maximum} (included above)")
    return {"table": "\n".join(lines), "alert": "\n".join(alert), "current": current}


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
    burstable = False
    cpu_width = len("Processor")
    for spec in json.loads(descriptions):
        name = spec["type"]
        if name.startswith("mac") or name not in zones or (prefixes and not name.startswith(prefixes)):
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

        burstable = burstable or spec.get("burstable", False)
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
    help_command = highlight("./infra/scripts/list-machines.sh --help", palette.get("command"), bold=True)
    type_label = "type" if len(rows) == 1 else "types"
    lines = [f"{location} · {len(rows)} Linux {type_label} · USD/hour per instance · {help_command}", ""]
    disk, ipv4 = additional_prices(options, datetime.now(UTC))
    extra = combined_price(disk, ipv4)
    style = palette.get("additional" if extra is not None else "warning")
    lines.append(highlight(f"Additional costs per instance: {hourly_price(extra, approximate=True)}", style, bold=True))
    lines.append(
        f"  {options['root_volume_size_gib']} GiB gp3 disk {hourly_price(disk, approximate=True)}"
        f" · Public IPv4 {hourly_price(ipv4)}"
    )
    if burstable:
        lines.append(highlight("Burstable instances in Unlimited mode may incur surplus CPU credit charges.", palette.get("warning")))
    lines.append("")
    if trials:
        trial_price, trial = min(trials)
        offer = highlight(f"${bench_usd(trial_price)}/h", palette.get("price"))
        lines.append(f"To launch the cheapest Spot Instance with full CPU counters ({offer}), run")
        lines.append(launch_command(trial, palette))
        if metals and min(metals)[1] != trial:
            metal_price, metal = min(metals)
            offer = highlight(f"${bench_usd(metal_price)}/h", palette.get("price"))
            lines.append(f"To launch the cheapest bare-metal Spot Instance ({offer}), run")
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


def bench_session_table(sessions, instances, prices, now, palette, *, cost_heading, hardware=None, regional_prices=None,
                        inventory_warnings=()):
    current_time = datetime.fromtimestamp(now, UTC)
    states = {item["id"]: item["state"] for item in instances or []}
    zones = {}
    for session in sessions.values():
        if session.get("market") == "spot" and session.get("availability_zone"):
            zones.setdefault(session.get("instance_type"), set()).add(session["availability_zone"])
    offers = bench_spot_offers(zones, prices)
    rates = {(kind, offer["zone"]): Decimal(offer["price"]) for kind, entries in offers.items() for offer in entries}
    rows = [("SESSION NAME", "TYPE", "MARKET", "ZONE", "STATE", "TIME LEFT", "EST./H", "MAX/H")]
    estimated = maximum = additional = Decimal(0)
    additional_label = "disk"
    burstable = False
    builders = {name for name, record in sessions.items()
                if record.get("operation") or (record.get("image") or {}).get("mode") == "builder"}
    for name in sorted(sessions, key=builders.__contains__):
        session = sessions[name]
        kind, zone = session.get("instance_type", "-"), session.get("availability_zone", "-")
        market = session.get("market", "-")
        state = states.get(session.get("instance_id"), "unknown" if instances is None else "not found")
        if not session.get("instance_id"):
            state = "starting" if session.get("busy") else "incomplete"
        if session.get("invalid"):
            state = "invalid state"
        if session.get("inventory_conflict"):
            state = "conflict"
        estimate = limit = remaining = "-"
        if state in ("running", "pending", "stopped"):
            session = bench_priced_session(session, regional_prices or {})
            rate, cap, extra = hourly_costs(session, state, rates.get((kind, zone)), current_time)
            if session.get("deadline_unix") and (name in builders or state != "stopped"):
                seconds = int(session["deadline_unix"]) - now
                hours, remainder = divmod(seconds, 3600)
                remaining = f"{hours:02}:{remainder // 60:02}:{remainder % 60:02}" if seconds > 0 else "passed"
            if state != "stopped":
                additional_label = "disk and public IPv4"
                burstable = burstable or bool(re.match(r"^t[0-9]", kind))
            additional = combined_price(additional, extra)
            estimated = combined_price(estimated, rate)
            maximum = combined_price(maximum, cap)
            if rate is not None:
                estimate = cost(rate)
            if cap is not None:
                limit = cost(cap, maximum=True)
        elif state != "terminated":
            estimated = maximum = additional = None
        rows.append((name, kind, market.title(), zone, state, remaining, estimate, limit))

    widths = [max(map(len, column)) for column in zip(*rows)]
    lines = []
    for index, row in enumerate(rows):
        if index and row[0] in builders and rows[index - 1][0] not in builders:
            lines.append(highlight("TEMPORARY IMAGE BUILDERS", palette.get("heading"), bold=True))
        state_color = "success" if row[4] == "running" else "warning"
        styles = ("value", None, None, None, state_color, "error" if row[5] == "passed" else "limit", "price", "limit")
        cells = []
        for column, value in enumerate(row):
            cell = value.rjust(widths[column]) if column >= 5 else value.ljust(widths[column])
            cells.append(highlight(cell, palette.get(styles[column] if index else "heading"), bold=index == 0))
        lines.append("  ".join(cells))
        if index and sessions[row[0]].get("instance_id") and row[1] != "-":
            lines.append("  " + bench_session_hardware((hardware or {}).get(row[1]), palette))
        if index and row[0] in builders:
            builder = sessions[row[0]]
            if builder.get("operation"):
                lines.append(f"  {builder['operation']}")
            if builder.get("inventory_conflict"):
                recovery = "Verify the builder ID and tags before cleanup."
            elif builder.get("busy"):
                recovery = "Build in progress."
            elif builder.get("needs_recovery"):
                recovery = "Run `make bootstrap` in a terminal to recover this AMI build."
            else:
                recovery = f"Clean up with `make down ARGS='--name {row[0]}'`."
            lines.append(f"  {builder.get('instance_id', 'Instance ID unavailable')} · {recovery}")
        if index and sessions[row[0]].get("instance_hint") and row[4] not in ("terminated", "shutting-down"):
            identifier = "" if row[0] in builders else f"{sessions[row[0]]['instance_id']} · "
            lines.append(highlight(f"  {identifier}Incomplete launch. Check whether AWS has scheduled termination.", palette.get("warning")))
    if not sessions and not inventory_warnings:
        lines.append("No sessions recorded in this checkout. `make list-machines` shows available instance types.")
    if inventory_warnings:
        if not sessions:
            lines.clear()
        lines.append(highlight("AWS RESOURCES TO CHECK", palette.get("warning"), bold=True))
        lines.extend(f"  {message}" for message in inventory_warnings)
        lines.append("  AWS may still be billing for these resources. Check the IDs in AWS, then clean up from the original checkout.")
        estimated = maximum = additional = None
    if sessions:
        total = highlight(cost(estimated), palette.get("warning" if estimated is None else "price"), bold=True)
        cap = highlight(cost(maximum, maximum=True), palette.get("warning" if maximum is None else "limit"), bold=True)
        lines.extend(("", cost_heading))
        lines.append(f"  Estimated {total} · Maximum {cap}")
        if additional is None:
            lines.append(highlight("  Disk + public IPv4 cost unavailable.", palette.get("warning")))
        elif additional:
            lines.append(highlight(f"  Includes ~{cost(additional)} for {additional_label}.", palette.get("additional"), bold=True))
        if burstable:
            lines.append(highlight("  Excludes any surplus CPU credits for burstable instances.", palette.get("warning")))
        if any(not session.get("instance_hint") and session.get("instance_id") for session in sessions.values()):
            lines.append("For details, run `make status ARGS='-n <name>'`.")
    return "\n".join(lines)


class FilterModule:
    def filters(self):
        return {
            "bench_image_rates": bench_image_rates,
            "bench_additional_prices": bench_additional_prices,
            "bench_price_services": bench_price_services,
            "bench_priced_session": bench_priced_session,
            "bench_saved_hardware": bench_saved_hardware,
            "bench_instance_hardware": bench_instance_hardware,
            "bench_session_hardware": bench_session_hardware,
            "bench_session_costs": bench_session_costs,
            "bench_duration": bench_duration,
            "bench_session_table": bench_session_table,
            "bench_standard_usage": bench_standard_usage,
            "bench_launch_error_code": bench_launch_error_code,
            "bench_machine_zones": bench_machine_zones,
            "bench_spot_offers": bench_spot_offers,
            "bench_usd": bench_usd,
            "benchmark_machines": benchmark_machines,
            "spot_interruptions": spot_interruptions,
        }
