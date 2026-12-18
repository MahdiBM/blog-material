import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from infra.ansible.playbooks.filter_plugins import machines, terminal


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
                    message = terminal.bench_message("Run `make up` with `--name`.")
                options.update(bare_metal=True, palette=palette, table_heading=title)
                listing = machines.benchmark_machines(specs, {"c8g.metal": ["az-a"]}, "[]", "", "eu-central-1", options)
                overview = machines.bench_session_table({}, [], "[]", 0, palette, cost_heading="")

                self.assertIn(heading + "── INSTANCE TYPES", title)
                self.assertIn(heading + "TYPE", listing)
                self.assertIn(heading + "SESSION NAME", overview)
                self.assertIn(command + "./infra/list-machines.sh --help", listing)
                self.assertIn(command + "`make up`\033[0m", message)
                self.assertIn(command + "`--name`\033[0m", message)

    @patch.dict("os.environ", {"TERM": "xterm-256color", "NO_COLOR": "1"})
    def test_no_color_keeps_headings_and_commands_plain(self):
        with patch.object(terminal, "PALETTE", terminal.bench_palette(True, "dark")):
            self.assertEqual(terminal.bench_heading("INSTANCE TYPES"), "── INSTANCE TYPES ".ljust(60, "─"))
            self.assertEqual(terminal.bench_message("Run `make up`."), "Run `make up`.")


class SpotOfferTests(unittest.TestCase):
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
        names = ("c8g.metal", "m8g.metal")
        specs = json.dumps([
            {"type": name, "architectures": ["arm64"], "metal": True, "spot": True, "vcpus": 64, "memory": 65536}
            for name in names
        ])
        zones = machines.bench_machine_zones('["c8g.metal/az-a", "m8g.metal/az-b"]', '["az-b"]')
        prices = json.dumps([
            {"type": "c8g.metal", "zone": "az-a", "price": "0.01"},
            {"type": "m8g.metal", "zone": "az-b", "price": "0.25"},
        ])
        options = dict.fromkeys(("family", "min_gen", "max_gen", "min_cpu", "max_cpu", "arch", "pmu"), "")
        options.update(bare_metal=True, palette={}, table_heading=terminal.bench_heading("INSTANCE TYPES"))
        on_demand = dict.fromkeys(names, (Decimal("1"), "CPU"))

        with patch.object(machines, "on_demand_products", return_value=on_demand), patch.object(
            machines, "spot_interruptions", return_value={}
        ):
            table = machines.benchmark_machines(specs, zones, prices, "", "eu-central-1", options)
            without_spot = machines.benchmark_machines(specs, zones, "[]", "", "eu-central-1", options)
            no_match = machines.benchmark_machines("[]", zones, prices, "", "eu-central-1", options)

        self.assertIn("You can broaden the filters", without_spot)
        self.assertNotIn("make up", without_spot)
        self.assertIn("make list-machines ARGS=--help", no_match)
        self.assertNotIn("── INSTANCE TYPES", no_match)
        self.assertLess(table.index("make up"), table.index("── INSTANCE TYPES"))
        self.assertLess(table.index("── INSTANCE TYPES"), table.index("Interrupted ="))

        self.assertIn("Cheapest Spot Instance with full CPU counters ($0.2500/h)", table)
        self.assertIn("make up ARGS='--name instance-m8g --type m8g.metal --hours 1 --market spot'", table)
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
        options.update(family="x,u", bare_metal=False, palette={}, table_heading=terminal.bench_heading("INSTANCE TYPES"))

        table = machines.benchmark_machines(specs, zones, prices, pricing, "eu-central-1", options)

        self.assertRegex(table, r"(?m)^x2idn\.32xlarge\s+x86_64\s+\$6\.0000\s+5-10%\s+-\s+Intel Xeon\s+128\s+2048\s+\$26\.0000$")
        self.assertRegex(table, r"(?m)^u-6tb1\.56xlarge\s+x86_64\s+-\s+-\s+-\s+Intel Xeon\s+224\s+6144\s+\$57\.0000$")
        self.assertNotIn("c8i.large", table)
