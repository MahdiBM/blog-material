import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from jsonschema import Draft7Validator

from infra.ansible.config import CONFIG_NAME, INFRA, LOCAL_CONFIG_NAME, SCHEMA_PATH, initialize_config, read_config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / CONFIG_NAME
        self.local_path = self.path.with_name(LOCAL_CONFIG_NAME)
        self.base = json.loads((INFRA / CONFIG_NAME).read_text())
        self.local_defaults = {key: value for key, value in self.base.items() if key != "ubuntu_release"}
        self.local_defaults["bootstrap"] = {
            key: value for key, value in self.base["bootstrap"].items() if key != "policy_id"
        }
        self.path.write_text(json.dumps(self.base))

    def write_base(self, config):
        self.path.chmod(0o600)
        self.path.write_text(json.dumps(config))

    def write_local(self, **settings):
        self.local_path.write_text(json.dumps({
            "$schema": self.base["$schema"],
            "bootstrap": {"alerts_email": "alerts@example.org"},
            **settings,
        }))
        self.local_path.chmod(0o600)

    def test_base_and_local_configs_share_a_valid_schema(self):
        self.assertEqual(self.base["$schema"], "./config.schema.json")
        self.assertEqual(INFRA / self.base["$schema"], SCHEMA_PATH)
        schema = json.loads(SCHEMA_PATH.read_text())
        Draft7Validator.check_schema(schema)
        properties = schema["properties"]
        self.assertEqual(properties.keys(), self.base.keys())
        self.assertEqual(properties["$schema"]["default"], self.base["$schema"])
        self.assertNotIn("default", properties["ubuntu_release"])
        self.assertEqual(properties["bootstrap"]["properties"].keys(), self.base["bootstrap"].keys())
        self.assertNotIn("default", properties["bootstrap"]["properties"]["policy_id"])
        validator = Draft7Validator(schema)
        validator.validate(self.base)
        initialize_config(self.path)
        local = json.loads(self.local_path.read_text())
        self.assertEqual(local["$schema"], self.base["$schema"])
        local["bootstrap"]["alerts_email"] = "alerts@example.org"
        validator.validate(local)

    def test_initialization_copies_local_defaults_to_private_config(self):
        self.assertEqual(initialize_config(self.path), self.base)
        self.assertEqual(self.local_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o222, 0)
        local = json.loads(self.local_path.read_text())
        self.assertEqual(local, self.local_defaults)
        self.assertIsNone(local["bootstrap"]["alerts_email"])
        with self.assertRaisesRegex(ValueError, r"bootstrap\.alerts_email"):
            read_config(self.path)

    def test_first_read_creates_local_file_and_requires_the_email(self):
        with self.assertRaisesRegex(ValueError, r"bootstrap\.alerts_email"):
            read_config(self.path)
        self.assertEqual(self.local_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.stat().st_mode & 0o222, 0)
        local = json.loads(self.local_path.read_text())
        self.assertEqual(local, self.local_defaults)
        self.assertIsNone(local["bootstrap"]["alerts_email"])

    def test_price_and_cleanup_reads_allow_an_unset_email(self):
        effective = read_config(self.path, require_email=False)
        self.assertIsNone(effective["bootstrap"]["alerts_email"])
        self.assertIsNone(json.loads(self.local_path.read_text())["bootstrap"]["alerts_email"])
        self.assertEqual(effective, self.base)

    def test_initialization_fills_missing_bootstrap_settings(self):
        self.local_path.write_text("{}")
        self.assertEqual(read_config(self.path, require_email=False, initialize=False), self.base)
        self.assertEqual(self.local_path.read_text(), "{}")
        self.assertEqual(initialize_config(self.path), self.base)
        self.assertEqual(json.loads(self.local_path.read_text()), self.local_defaults)

    def test_nested_overrides_replace_arrays_and_retain_base_schema(self):
        selectors = ["6.4", "6.4.4", "main-snapshot", "main-snapshot-2026-12-18", "6.4-snapshot", "6.4.x-snapshot", "6.4.4-snapshot"]
        base = self.base | {"$schema": "./editor.schema.json", "additional_swift_toolchains": ["6.4.3"]}
        overrides = {
            "alerts_email": "alerts@example.org",
            "additional_budget_alerts_usd": [8],
            "policy_id": "invalid/policy",
        }
        self.write_base(base)
        self.write_local(**{
            "$schema": "urn:example:editor-schema",
            "bootstrap": overrides,
            "ubuntu_release": "24.04",
            "additional_swift_toolchains": selectors,
        })
        expected = base | {
            "bootstrap": base["bootstrap"] | overrides | {"policy_id": base["bootstrap"]["policy_id"]},
            "ubuntu_release": "24.04",
            "additional_swift_toolchains": selectors,
        }
        self.assertEqual(read_config(self.path), expected)
        self.assertEqual(initialize_config(self.path), expected)
        local = json.loads(self.local_path.read_text())
        self.assertEqual(local["ubuntu_release"], "24.04")
        self.assertEqual(local["bootstrap"]["policy_id"], overrides["policy_id"])

    def test_local_policy_id_is_ignored_and_preserved(self):
        email = {"alerts_email": "alerts@example.org"}
        expected = self.base | {"bootstrap": self.base["bootstrap"] | email}
        for policy_id in ("mahdibm-materials-bootstrap-v1", "invalid/policy", None, {"policy": "local"}):
            with self.subTest(policy_id=policy_id):
                self.write_local(**(self.local_defaults | {
                    "bootstrap": self.local_defaults["bootstrap"] | email | {"policy_id": policy_id},
                }))
                original_local = self.local_path.read_bytes()
                self.assertEqual(read_config(self.path), expected)
                self.assertEqual(initialize_config(self.path), expected)
                self.assertEqual(self.local_path.read_bytes(), original_local)

    def test_initialization_fills_missing_settings_and_updates_the_old_schema(self):
        base = self.base | {
            "root_volume_size_gib": 32,
            "additional_swift_toolchains": ["6.4.3"],
        }
        overrides = {
            "alerts_email": "alerts@example.org",
            "additional_budget_alerts_usd": [],
        }
        selectors = ["6.4"]
        self.write_base(base)
        self.write_local(**{
            "$schema": "./config.local.schema.json",
            "bootstrap": overrides,
            "additional_swift_toolchains": selectors,
        })
        expected = base | {
            "bootstrap": base["bootstrap"] | overrides,
            "additional_swift_toolchains": selectors,
        }
        self.assertEqual(initialize_config(self.path), expected)
        self.assertEqual(json.loads(self.local_path.read_text()), self.local_defaults | {
            "bootstrap": self.local_defaults["bootstrap"] | overrides,
            "root_volume_size_gib": base["root_volume_size_gib"],
            "additional_swift_toolchains": selectors,
        })
        self.assertEqual(self.local_path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(read_config(self.path), expected)

    def test_project_pins_follow_tracked_defaults_without_local_overrides(self):
        previous = self.base | {
            "ubuntu_release": "24.04",
            "bootstrap": self.base["bootstrap"] | {"policy_id": "mahdibm-materials-bootstrap-v1"},
        }
        self.write_base(previous)
        self.assertEqual(initialize_config(self.path), previous)
        original_local = self.local_path.read_bytes()
        self.write_base(self.base)
        self.assertEqual(read_config(self.path, require_email=False), self.base)
        self.assertEqual(initialize_config(self.path), self.base)
        self.assertEqual(self.local_path.read_bytes(), original_local)

    def test_repeated_reads_and_initialization_preserve_complete_local_config(self):
        initialize_config(self.path)
        local = self.local_defaults | {
            "bootstrap": self.local_defaults["bootstrap"] | {
                "alerts_email": "alerts@example.org",
                "additional_budget_alerts_usd": [],
            },
            "root_volume_size_gib": 32,
            "additional_swift_toolchains": ["6.4"],
        }
        self.write_local(**local)
        self.write_base(self.base | {
            "bootstrap": self.base["bootstrap"] | {
                "monthly_budget_usd": 40,
                "additional_budget_alerts_usd": [20],
            },
            "root_volume_size_gib": 64,
            "additional_swift_toolchains": ["6.4.3"],
        })
        original_base = self.path.read_bytes()
        original_local = self.local_path.read_bytes()
        expected = self.base | local | {"bootstrap": self.base["bootstrap"] | local["bootstrap"]}
        self.assertEqual(read_config(self.path), expected)
        self.assertEqual(initialize_config(self.path), expected)
        self.assertEqual(read_config(self.path), expected)
        self.assertEqual(self.local_path.read_bytes(), original_local)
        self.assertEqual(self.path.read_bytes(), original_base)
        self.assertEqual(self.path.stat().st_mode & 0o222, 0)

    def test_base_required_keys_cannot_be_supplied_only_locally(self):
        self.write_local(
            bootstrap=self.base["bootstrap"] | {"alerts_email": "alerts@example.org"},
            root_volume_size_gib=self.base["root_volume_size_gib"],
            additional_swift_toolchains=self.base["additional_swift_toolchains"],
            ubuntu_release=self.base["ubuntu_release"],
        )
        for key in self.base:
            missing = {name: value for name, value in self.base.items() if name != key}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key.replace("$", r"\$")):
                self.write_base(missing)
                read_config(self.path)

        for key in self.base["bootstrap"]:
            missing = {name: value for name, value in self.base["bootstrap"].items() if name != key}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                self.write_base(self.base | {"bootstrap": missing})
                read_config(self.path)

    def test_invalid_base_and_override_values_are_each_rejected(self):
        cases = (
            ("image_id", "ami-1234567890abcdef0"),
            ("swift_version", "6.4.4"),
            ("swiftly_version", "1.2.0"),
            ("swiftly_sha256", {"x86_64": "a" * 64}),
            ("ami_builder_instance_types", {"x86_64": ["c7i.large"]}),
            ("root_volume_size_gib", True),
            ("root_volume_size_gib", "20"),
            ("root_volume_size_gib", 20.0),
            ("additional_swift_toolchains", "6.4"),
            ("ubuntu_release", "not-a-release"),
            ("bootstrap", []),
            ("bootstrap", {"use_ami": False}),
            ("bootstrap", {"monthly_budget_usd": "10"}),
            ("bootstrap", {"extra_setting": False}),
        )
        for key, value in cases:
            with self.subTest(file="base", key=key, value=value):
                base_value = self.base["bootstrap"] | value if key == "bootstrap" and isinstance(value, dict) else value
                self.write_base(self.base | {key: base_value})
                self.write_local()
                with self.assertRaises(ValueError):
                    read_config(self.path, require_email=False)
            with self.subTest(file="local", key=key, value=value):
                self.write_base(self.base)
                self.write_local(**{key: value})
                original_local = self.local_path.read_bytes()
                with self.assertRaises(ValueError):
                    read_config(self.path, require_email=False)
                self.assertEqual(self.local_path.read_bytes(), original_local)

    def test_invalid_tracked_policy_id_is_rejected(self):
        self.write_local(bootstrap={
            "alerts_email": "alerts@example.org",
            "policy_id": self.base["bootstrap"]["policy_id"],
        })
        for policy_id in ("invalid/policy", None, {"policy": "tracked"}):
            with self.subTest(policy_id=policy_id):
                self.write_base(self.base | {"bootstrap": self.base["bootstrap"] | {"policy_id": policy_id}})
                with self.assertRaisesRegex(ValueError, r"bootstrap\.policy_id"):
                    read_config(self.path)

    def test_bad_selectors_are_rejected(self):
        for selector in ("", "latest", "-6.4", "6..4", "6.4.4 ", "6.4.4\n", "../6.4.4", "main-snapshot-26-12-18", None):
            with self.subTest(selector=selector), self.assertRaisesRegex(ValueError, r"additional_swift_toolchains\[0\]"):
                self.write_local(additional_swift_toolchains=[selector])
                read_config(self.path)

    def test_rejects_duplicate_keys_and_non_json_values_in_both_files(self):
        for path in (self.path, self.local_path):
            for payload, message in (
                ('{"bootstrap":', r"as JSON\."),
                ('{"bootstrap": {"monthly_budget_usd": 10, "monthly_budget_usd": 20}}', "Duplicate key 'monthly_budget_usd'"),
                ('{"root_volume_size_gib": NaN}', "NaN is not a JSON number"),
                ("[]", "must contain a JSON object"),
            ):
                with self.subTest(file=path.name, payload=payload):
                    self.write_base(self.base)
                    self.write_local()
                    path.write_text(payload)
                    with self.assertRaisesRegex(ValueError, message):
                        read_config(self.path)
                    self.assertEqual(path.read_text(), payload)

    def test_disk_bounds(self):
        for size in (16, 65536):
            with self.subTest(size=size):
                self.write_local(root_volume_size_gib=size)
                self.assertEqual(read_config(self.path)["root_volume_size_gib"], size)
        for size in (15, 65537):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, "root_volume_size_gib"):
                self.write_local(root_volume_size_gib=size)
                read_config(self.path)
        self.write_base(self.base | {"root_volume_size_gib": 15})
        self.write_local(root_volume_size_gib=20)
        with self.assertRaisesRegex(ValueError, "root_volume_size_gib"):
            read_config(self.path)

    def test_invalid_email_is_redacted_even_when_an_unset_email_is_allowed(self):
        for address in ("private-address @example.org", ""):
            for file in ("base", "local"):
                with self.subTest(file=file, address=address):
                    self.write_base(self.base | {
                        "bootstrap": self.base["bootstrap"] | {"alerts_email": address if file == "base" else None},
                    })
                    self.write_local(bootstrap={"alerts_email": address if file == "local" else "alerts@example.org"})
                    with self.assertRaisesRegex(ValueError, r"bootstrap\.alerts_email") as error:
                        read_config(self.path, require_email=False)
                    if address:
                        self.assertNotIn("private-address", str(error.exception))

    def test_alerts_email_must_be_null_in_public_defaults(self):
        address = "private-address@example.org"
        self.write_base(self.base | {"bootstrap": self.base["bootstrap"] | {"alerts_email": address}})
        self.write_local()
        with self.assertRaisesRegex(ValueError, "config.local.json") as error:
            read_config(self.path, require_email=False)
        self.assertNotIn(address, str(error.exception))
