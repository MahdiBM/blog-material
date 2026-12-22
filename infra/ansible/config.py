import hashlib
import json
import os
import sys
import tempfile
from functools import cache
from pathlib import Path


INFRA = Path(__file__).resolve().parent.parent
CONFIG_NAME = "config.json"
LOCAL_CONFIG_NAME = "config.local.json"
SCHEMA_PATH = INFRA / "config.schema.json"


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate key {key!r}.")
        result[key] = value
    return result


def invalid_constant(value):
    raise ValueError(f"{value} is not a JSON number.")


def read_object(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant)
    except (OSError, ValueError) as error:
        raise ValueError(f"Could not read {path} as JSON.\n{error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object.")
    return value


@cache
def config_validator():
    from jsonschema import Draft7Validator, validators

    integer = Draft7Validator.TYPE_CHECKER.redefine("integer", lambda _, value: type(value) is int)
    return validators.extend(Draft7Validator, type_checker=integer)(read_object(SCHEMA_PATH))


def validate(config, path):
    errors = []
    for error in config_validator().iter_errors(config):
        if list(error.path) == ["bootstrap", "alerts_email"]:
            errors.append("bootstrap.alerts_email must contain exactly one @ and no whitespace.")
        else:
            errors.append(f"{error.json_path}: {error.message}")
    if errors:
        raise ValueError(f"Invalid configuration in {path}.\n" + "\n".join(errors))


def write_local_config(local, previous, contents):
    with tempfile.NamedTemporaryFile(dir=local.parent, prefix=f"{local.name}.", suffix=".tmp", delete=False) as temp:
        try:
            temp.write(contents)
            temp.flush()
            if previous is None:
                os.link(temp.name, local)
            elif local.is_symlink() or read_object(local) != previous:
                raise ValueError(f"Cannot safely update {local}. Check the file and retry.")
            else:
                os.replace(temp.name, local)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def read_defaults(path):
    base = read_object(path)
    validate(base, path)
    if "ubuntu_release" not in base or "policy_id" not in base["bootstrap"]:
        raise ValueError(f"{path} must define ubuntu_release and bootstrap.policy_id.")
    if base["bootstrap"]["alerts_email"] is not None:
        raise ValueError(f"Keep bootstrap.alerts_email null in {path}. Put the address in {path.with_name(LOCAL_CONFIG_NAME)}.")
    return base


def initialize_config(path):
    return read_config(path, require_email=False)


def read_config(path, *, require_email=True, initialize=True):
    path = Path(path)
    local = path.with_name(LOCAL_CONFIG_NAME)
    base = read_defaults(path)
    previous = read_object(local) if local.exists() else None
    overrides = previous or {}
    visible = {key: value for key, value in base.items() if key != "ubuntu_release"} | overrides
    bootstrap = overrides.get("bootstrap", {})
    if isinstance(bootstrap, dict):
        visible["bootstrap"] = {key: value for key, value in base["bootstrap"].items() if key != "policy_id"} | bootstrap
    settings = base | visible
    if isinstance(bootstrap, dict):
        settings["bootstrap"] = visible["bootstrap"] | {"policy_id": base["bootstrap"]["policy_id"]}
    validate(settings, local)
    visible["$schema"] = settings["$schema"] = base["$schema"]
    if initialize:
        mode = path.stat().st_mode
        if mode & 0o222:
            path.chmod(mode & ~0o222)
        if previous != visible:
            write_local_config(local, previous, (json.dumps(visible, indent=2, ensure_ascii=False) + "\n").encode())
    if require_email and settings["bootstrap"]["alerts_email"] is None:
        raise ValueError(f"Set bootstrap.alerts_email in {local} and run `make bootstrap`.")
    return settings


def session_settings(config):
    bootstrap = config["bootstrap"]
    email = bootstrap["alerts_email"]
    return {
        "policy_id": bootstrap["policy_id"],
        "alerts_email_sha256": hashlib.sha256(email.encode()).hexdigest() if email else None,
        "root_volume_size_gib": config["root_volume_size_gib"],
        "additional_swift_toolchains": config["additional_swift_toolchains"],
    }


if __name__ == "__main__":
    try:
        if sys.argv[1] == "--init":
            initialize_config(INFRA / CONFIG_NAME)
        else:
            settings = read_config(sys.argv[1], require_email="--require-email" in sys.argv[2:])
            print(json.dumps(session_settings(settings)))
    except (OSError, ValueError) as error:
        sys.exit(str(error))
