import json
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

from infra.ansible.playbooks.filter_plugins import machines, terminal


def price_list(*prices):
    return json.dumps({"PriceList": [
        json.dumps({
            "product": {"attributes": {"usagetype": usage}},
            "terms": {"OnDemand": {"term": {"priceDimensions": {"rate": {"unit": unit, "pricePerUnit": {"USD": price}}}}}},
        })
        for usage, unit, price in prices
    ]})


class SessionCostTests(unittest.TestCase):
    def test_regional_prices_use_single_az_gp3_and_in_use_ipv4(self):
        products = {
            "AmazonEC2": price_list(("USE2-EBS:VolumeUsage.MULTI_AZ_1.gp3", "GB-Mo", "0.16"), ("USE2-EBS:VolumeUsage.gp3", "GB-Mo", "0.08")),
            "AmazonVPC": price_list(("USE2-PublicIPv4:IdleAddress", "Hrs", "0.01"), ("USE2-PublicIPv4:InUseAddress", "Hrs", "0.005")),
        }
        prices = machines.bench_additional_prices(products)
        self.assertEqual(prices, {"gp3_monthly_usd_per_gib": "0.08", "ipv4_hourly_usd": "0.005"})
        for year, month, days, size in ((2026, 12, 31, 20), (2028, 2, 29, 32)):
            with self.subTest(month=month, size=size):
                session = {"additional_prices": prices, "root_volume_size_gib": size}
                disk, ipv4 = machines.additional_prices(session, datetime(year, month, 1, tzinfo=UTC))
                self.assertEqual(disk, Decimal("0.08") * size / (days * 24))
                self.assertEqual(ipv4, Decimal("0.005"))

    def test_cross_month_extension_prices_only_the_added_time_at_the_new_rate(self):
        session = {
            "market": "on-demand", "minutes": 180, "hourly_price_usd": "0.0534", "root_volume_size_gib": 32,
            "deadline_unix": int(datetime(2027, 2, 1, 1, tzinfo=UTC).timestamp()),
            "additional_prices": {"gp3_monthly_usd_per_gib": "0.08", "ipv4_hourly_usd": "0.005"},
        }
        costs = machines.bench_session_costs(session, "", {}, 60)
        self.assertIn("Estimated $0.1859 (instance $0.1602, disk + public IPv4 $0.0257)", costs["alert"])
        self.assertIn("Maximum $0.1859 (instance $0.1602, disk + public IPv4 $0.0257)", costs["alert"])
        self.assertIn("Extension (1 h) · Estimated $0.0622 · Maximum $0.0623 (included above)", costs["table"])
        self.assertIn("32 GiB gp3 disk", costs["alert"])

    def test_disk_proration_splits_partial_hours_at_midnight_utc(self):
        session = {"root_volume_size_gib": 20, "additional_prices": {"gp3_monthly_usd_per_gib": "0.08"}}
        start = datetime(2028, 2, 29, 23, 55, tzinfo=UTC)
        expected = Decimal("1.60") * 5 / (29 * 1440) + Decimal("1.60") * 12 / (31 * 1440)
        self.assertEqual(machines.additional_prices(session, start, 17), (expected, None))

    def test_session_prorates_instance_ipv4_and_legacy_disk_to_the_minute(self):
        session = {
            "market": "on-demand", "minutes": 19, "hourly_price_usd": "0.018",
            "additional_prices": {"disk_hourly_usd": "0.013", "ipv4_hourly_usd": "0.005"},
        }
        costs = machines.bench_session_costs(session, "", {}, 17)
        self.assertIn("Estimated $0.0114 (instance $0.0057, disk + public IPv4 $0.0057)", costs["alert"])
        self.assertIn("Maximum $0.0114 (instance $0.0057, disk + public IPv4 $0.0057)", costs["alert"])
        self.assertIn("Extension (17 min) · Estimated $0.0102 · Maximum $0.0102 (included above)", costs["table"])

    def test_duration_formats_hours_and_remaining_minutes(self):
        self.assertEqual(machines.bench_duration(77), "1 h 17 min")

    @patch.object(machines, "datetime", wraps=datetime)
    def test_current_cost_uses_this_month_and_only_billable_resources(self, clock):
        clock.now.return_value = datetime(2027, 2, 1, 0, 30, tzinfo=UTC)
        session = {
            "state": "running", "market": "on-demand", "minutes": 180, "hourly_price_usd": "0.0534",
            "deadline_unix": int(datetime(2027, 2, 1, 1, tzinfo=UTC).timestamp()), "root_volume_size_gib": 32,
            "additional_prices": {"gp3_monthly_usd_per_gib": "0.08", "ipv4_hourly_usd": "0.005"},
        }
        costs = machines.bench_session_costs(session, "", {})
        self.assertEqual(costs["current"], "Estimated $0.0622/h · Maximum $0.0623/h")
        self.assertIn("$0.1859", costs["table"])
        for state, current in (("stopped", "32 GiB gp3 disk only · ~$0.0038/h"), ("terminated", "Terminated · $0.0000/h")):
            with self.subTest(state=state):
                costs = machines.bench_session_costs({**session, "state": state}, "", {})
                self.assertEqual(costs["current"], current)
                self.assertEqual(costs["table"], "")

    def test_missing_rates_are_retried_once_per_service_without_overwriting_known_prices(self):
        first = {"instance_id": "a", "root_volume_size_gib": 20, "additional_prices": {"ipv4_hourly_usd": "0.005"}}
        second = {"instance_id": "b", "root_volume_size_gib": 32, "additional_prices": {"gp3_monthly_usd_per_gib": "0.08"}}
        states = [{"id": "a", "state": "running"}, {"id": "b", "state": "stopped"}]
        self.assertEqual(machines.bench_price_services([first, second], states), ["AmazonEC2"])
        states[1]["state"] = "running"
        self.assertEqual(machines.bench_price_services([first, second], states), ["AmazonEC2", "AmazonVPC"])
        prices = {"gp3_monthly_usd_per_gib": "0.09", "ipv4_hourly_usd": "0.006"}
        self.assertEqual(machines.bench_priced_session(first, prices)["additional_prices"]["ipv4_hourly_usd"], "0.005")
        self.assertEqual(machines.bench_priced_session(second, prices)["additional_prices"]["gp3_monthly_usd_per_gib"], "0.08")
        self.assertEqual(machines.bench_price_services([first], [{"id": "a", "state": "terminated"}]), [])

    def test_rejects_missing_ambiguous_and_invalid_rates_independently(self):
        disk = ("EBS:VolumeUsage.gp3", "GB-Mo", "0.08")
        for raw in (
            "", "{}", price_list(), price_list(disk, disk), price_list((disk[0], "Hrs", "0.08")),
            *(price_list((disk[0], disk[1], invalid)) for invalid in ("0", "-1", "NaN", "Infinity", "bad")),
        ):
            with self.subTest(raw=raw):
                prices = machines.bench_additional_prices({
                    "AmazonEC2": raw, "AmazonVPC": price_list(("PublicIPv4:InUseAddress", "Hrs", "0.005")),
                })
                self.assertEqual(prices, {"gp3_monthly_usd_per_gib": None, "ipv4_hourly_usd": "0.005"})

    def test_missing_spot_price_preserves_the_maximum_and_plain_alert(self):
        session = {
            "market": "spot", "minutes": 180, "availability_zone": "us-east-2b", "hourly_price_usd": "0.0534",
            "additional_prices": {"disk_hourly_usd": "0.002150537634408602150537634409", "ipv4_hourly_usd": "0.005"},
        }
        costs = machines.bench_session_costs(session, "None", {"price": "32", "limit": "33", "additional": "36"}, 60)
        self.assertIn("\033[1;36m", costs["table"])
        self.assertIn("unavailable", costs["table"])
        self.assertNotIn("\033", costs["alert"])
        self.assertIn("Estimated unavailable", costs["alert"])
        self.assertIn("Maximum $0.1817 (instance $0.1602, disk + public IPv4 $0.0215)", costs["alert"])
        self.assertNotIn("Extension (", costs["alert"])


class ProcessorColorTests(unittest.TestCase):
    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": ""})
    def test_vendor_colors_preserve_the_architecture_and_plain_output(self):
        for background in ("dark", "light", None):
            palette = terminal.bench_palette(True, background)
            self.assertNotEqual(palette["purple"], palette["orange"])
            for cpu, color in (("Intel Xeon", "purple"), ("4th Gen AMD EPYC", "orange")):
                row = ("c8.large", "x86_64", "-", "-", "-", cpu, 2, "4", "-")
                colored = machines.format_row(row, 20, palette)
                self.assertIn(f"\033[{palette[color]}m{cpu}", colored)
                self.assertIn(f"\033[{palette['purple']}mx86_64", colored)
                self.assertNotIn("\033", machines.format_row(row, 20, {}))


class SessionHardwareTests(unittest.TestCase):
    @patch.object(machines, "full_counter_sizes", return_value=set())
    def test_virtual_machine_with_unconfirmed_counters(self, _sizes):
        spec = {
            "type": "c9gd.medium", "architectures": ["arm64"], "metal": False,
            "vcpus": 1, "memory": 2048, "processor": "AWS Graviton5",
        }

        line = machines.bench_session_hardware(spec, {})

        self.assertTrue(line.startswith("AWS Graviton5 · arm64 · 1 vCPU · 2 GiB RAM · "))
        self.assertIn("PMU: full support unconfirmed", line)

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": ""})
    @patch.object(machines, "full_counter_sizes", return_value={"*8a.24xlarge"})
    def test_full_counters_and_vendor_colors(self, _sizes):
        palette = terminal.bench_palette(True, "dark")
        for name, metal, cpu, color in (
            ("c8i.metal-24xl", True, "Intel Xeon", "purple"),
            ("c8a.24xlarge", False, "5th Gen AMD EPYC", "orange"),
        ):
            with self.subTest(name=name):
                spec = {
                    "type": name, "architectures": ["x86_64"], "metal": metal,
                    "vcpus": 96, "memory": 196608 + 512, "processor": cpu,
                }
                line = machines.bench_session_hardware(spec, {})
                colored = machines.bench_session_hardware(spec, palette)

                self.assertEqual(line, f"{cpu} · x86_64 · 96 vCPUs · 192.5 GiB RAM · PMU: full")
                self.assertIn(f"\033[{palette[color]}m{cpu}", colored)
                self.assertIn(f"\033[{palette['purple']}mx86_64", colored)


class TerminalColorTests(unittest.TestCase):
    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": ""})
    @patch.object(machines, "on_demand_products", return_value={})
    @patch.object(machines, "spot_interruptions", return_value={})
    def test_headings_use_a_different_color_from_commands(self, _interruptions, _products):
        specs = json.dumps([
            {"type": "c8g.metal", "architectures": ["arm64"], "metal": True, "spot": True, "vcpus": 64, "memory": 65536},
        ])
        options = dict.fromkeys(("family", "min_gen", "max_gen", "min_cpu", "max_cpu", "arch", "pmu"), "")

        for background in ("dark", "light", None):
            with self.subTest(background=background):
                palette = terminal.bench_palette(True, background)
                self.assertEqual(len({palette["heading"], palette["command"], palette["value"]}), 3)
                heading = f"\033[1;{palette['heading']}m"
                command = f"\033[1;{palette['command']}m"
                with patch.object(terminal, "PALETTE", palette):
                    title = terminal.bench_heading("INSTANCE TYPES")
                    message = terminal.bench_message("Run `make aws ARGS='login'`, then `make status`.")
                    self.assertEqual(terminal.bench_message("Unmatched `"), "Unmatched `")
                options.update(root_volume_size_gib=20, bare_metal=True, palette=palette, table_heading=title)
                options["additional_prices"] = {"disk_hourly_usd": "0.00215", "ipv4_hourly_usd": "0.005"}
                listing = machines.benchmark_machines(specs, {"c8g.metal": ["az-a"]}, "[]", "", "eu-central-1", options)
                overview = machines.bench_session_table({}, [], "[]", 0, palette, cost_heading="")

                self.assertIn(heading + "── INSTANCE TYPES", title)
                self.assertIn(f"\033[1;{palette['mint']}mAdditional costs per instance: ~$0.0072/h", listing)
                self.assertIn("20 GiB gp3 disk ~$0.0022/h · Public IPv4 $0.0050/h", listing)
                self.assertLess(listing.index("Additional costs"), listing.index("── INSTANCE TYPES"))
                self.assertNotIn("surplus CPU", listing)
                self.assertIn(heading + "TYPE", listing)
                self.assertIn(heading + "SESSION NAME", overview)
                self.assertIn(command + "./infra/scripts/list-machines.sh --help", listing)
                self.assertEqual(message, f"Run {command}make aws ARGS='login'\033[0m, then {command}make status\033[0m.")

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": "1"})
    def test_no_color_keeps_headings_and_commands_plain(self):
        with patch.object(terminal, "PALETTE", terminal.bench_palette(True, "dark")):
            self.assertEqual(terminal.bench_heading("INSTANCE TYPES"), "── INSTANCE TYPES ".ljust(60, "─"))
            message = "Run `make aws ARGS='login'`, then `make status`."
            self.assertEqual(terminal.bench_message(message), message)


class SpotOfferTests(unittest.TestCase):
    @patch.object(machines, "full_counter_sizes", return_value=set())
    @patch.object(machines, "spot_interruptions", return_value={})
    def test_credit_warning_only_for_visible_burstable_instances(self, _interruptions, _sizes):
        specs = json.dumps([
            {"type": name, "architectures": ["arm64"], "metal": False, "spot": False, "vcpus": 2,
             "memory": 4096, "burstable": burstable}
            for name, burstable in (("t4g.small", True), ("c8g.large", False))
        ])
        zones = {"t4g.small": ["az-a"], "c8g.large": ["az-a"]}
        options = dict.fromkeys(("family", "min_gen", "max_gen", "min_cpu", "max_cpu", "arch", "pmu"), "")
        options.update(root_volume_size_gib=20, bare_metal=False, palette={}, table_heading="INSTANCE TYPES")
        for family in ("", "c8g"):
            options["family"] = family
            listing = machines.benchmark_machines(specs, zones, "[]", '{"PriceList":[]}', "us-east-2", options)
            self.assertEqual("surplus CPU" in listing, not family)
            self.assertIn("Additional costs per instance: unavailable", listing)
            self.assertNotIn("\033", listing)

    def test_selects_the_cheapest_positive_price_per_eligible_zone(self):
        zones = machines.bench_machine_zones(
            '["c8g.large/az-a", "c8g.large/az-b", "c8g.large/az-c", "m8g.large/az-d"]',
            '["az-a", "az-b", "az-d"]',
        )
        prices = json.dumps([
            {"type": "c8g.large", "zone": zone, "price": price}
            for zone, price in (
                ("az-a", "10"), ("az-b", "3"), ("az-b", "2"), ("az-c", "0.01"),
                ("az-d", "0.02"), ("az-a", "0"), ("az-b", "-1"), ("az-a", "NaN"),
                ("az-a", "Infinity"), ("az-a", "invalid"),
            )
        ])

        self.assertEqual(machines.bench_spot_offers(zones, prices), {
            "c8g.large": [{"zone": "az-b", "price": "2"}, {"zone": "az-a", "price": "10"}],
        })

    def test_list_keeps_regionally_offered_types_and_recommends_a_usable_offer(self):
        names = ("c8g.metal", "m8g.metal", "mac2.metal")
        specs = json.dumps([
            {"type": name, "architectures": ["arm64"], "metal": True, "spot": name != "mac2.metal", "vcpus": 64, "memory": 65536}
            for name in names
        ])
        zones = machines.bench_machine_zones('["c8g.metal/az-a", "m8g.metal/az-b", "mac2.metal/az-b"]', '["az-b"]')
        prices = json.dumps([
            {"type": "c8g.metal", "zone": "az-a", "price": "0.01"},
            {"type": "m8g.metal", "zone": "az-b", "price": "0.25"},
        ])
        options = dict.fromkeys(("family", "min_gen", "max_gen", "min_cpu", "max_cpu", "arch", "pmu"), "")
        options.update(root_volume_size_gib=20, bare_metal=True, palette={}, table_heading=terminal.bench_heading("INSTANCE TYPES"))
        on_demand = dict.fromkeys(names, (Decimal("1"), "CPU"))

        with patch.object(machines, "on_demand_products", return_value=on_demand), patch.object(
            machines, "spot_interruptions", return_value={}
        ):
            table = machines.benchmark_machines(specs, zones, prices, "", "eu-central-1", options)
            without_spot = machines.benchmark_machines(specs, zones, "[]", "", "eu-central-1", options)
            no_match = machines.benchmark_machines("[]", zones, prices, "", "eu-central-1", options)

        self.assertIn("You can broaden the filters", without_spot)
        self.assertNotIn("make up", without_spot)
        self.assertNotIn("mac2.metal", table)
        self.assertIn("make list-machines ARGS=--help", no_match)
        self.assertNotIn("── INSTANCE TYPES", no_match)
        self.assertLess(table.index("make up"), table.index("── INSTANCE TYPES"))
        self.assertLess(table.index("── INSTANCE TYPES"), table.index("Interrupted ="))

        self.assertIn(
            "To launch the cheapest Spot Instance with full CPU counters ($0.2500/h), run\n"
            "  make up ARGS='--name instance-m8g --type m8g.metal --market spot'",
            table,
        )
        self.assertRegex(table, r"c8g\.metal\s+arm64\s+-\s+-\s+full")

    @patch.object(machines, "full_counter_sizes", return_value=set())
    @patch.object(machines, "spot_interruptions", return_value={"x2idn.32xlarge": "5-10%", "u-6tb1.56xlarge": "<5%"})
    def test_list_filters_x_and_high_memory_u_with_their_own_prices(self, _interruptions, _sizes):
        instances = (
            ("x2idn.32xlarge", 128, 2048, True, "26"),
            ("u-6tb1.56xlarge", 224, 6144, False, "57"),
            ("c8i.large", 2, 4, True, "0.1"),
        )
        specs = json.dumps([
            {"type": name, "architectures": ["x86_64"], "metal": False, "spot": spot, "vcpus": vcpus, "memory": ram * 1024}
            for name, vcpus, ram, spot, _ in instances
        ])
        zones = {name: ["az-a"] for name, *_ in instances}
        prices = json.dumps([
            {"type": "x2idn.32xlarge", "zone": "az-a", "price": "6"},
            {"type": "u-6tb1.56xlarge", "zone": "az-a", "price": "1"},
        ])
        pricing = json.dumps({"PriceList": [
            json.dumps({
                "product": {"attributes": {"instanceType": name, "physicalProcessor": "Intel Xeon"}},
                "terms": {"OnDemand": {"term": {"priceDimensions": {"hour": {"pricePerUnit": {"USD": price}}}}}},
            })
            for name, _, _, _, price in instances
        ]})
        options = dict.fromkeys(("min_gen", "max_gen", "min_cpu", "max_cpu", "arch", "pmu"), "")
        options.update(root_volume_size_gib=20, family="x,u", bare_metal=False, palette={}, table_heading=terminal.bench_heading("INSTANCE TYPES"))

        table = machines.benchmark_machines(specs, zones, prices, pricing, "eu-central-1", options)

        self.assertRegex(table, r"(?m)^x2idn\.32xlarge\s+x86_64\s+\$6\.0000\s+5-10%\s+-\s+Intel Xeon\s+128\s+2048\s+\$26\.0000$")
        self.assertRegex(table, r"(?m)^u-6tb1\.56xlarge\s+x86_64\s+-\s+-\s+-\s+Intel Xeon\s+224\s+6144\s+\$57\.0000$")
        self.assertNotIn("c8i.large", table)
