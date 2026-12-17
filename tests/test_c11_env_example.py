"""C11 acceptance 3: ``.env.example`` lists exactly the 4.1.1 variables and no secrets."""

from __future__ import annotations

from c11_deploy import (
    APP_SERVICES,
    ENV_EXAMPLE,
    all_vars,
    interpolate,
    load_compose,
    parse_env_file,
    required_env,
)
from protect_visits.config import config_from_env


def test_lists_exactly_the_4_1_1_variables_once() -> None:
    names = [key for key, _ in parse_env_file(ENV_EXAMPLE)]
    assert len(names) == len(set(names)), "no duplicates"
    assert set(names) == {v.name for v in all_vars()}


def test_secrets_are_blank_and_defaults_match() -> None:
    values = dict(parse_env_file(ENV_EXAMPLE))
    for var in all_vars():
        value = values[var.name]
        if var.secret or var.required:
            assert value == "", f"{var.name} must be blank in the committed file"
        else:
            assert value == (var.default or ""), var.name


def test_required_variables_come_first() -> None:
    by_name = {v.name: v for v in all_vars()}
    flags = [by_name[key].required for key, _ in parse_env_file(ENV_EXAMPLE)]
    first_optional = flags.index(False)
    assert all(flags[:first_optional]) and not any(flags[first_optional:])
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert text.index("Required") < text.index("Optional")


def test_no_test_only_or_unknown_variables() -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "PV_FAKE" not in text
    for key, value in parse_env_file(ENV_EXAMPLE):
        assert key.startswith("PV_"), key
        assert not value.startswith(("'", '"')), f"{key}: no quotes (Portainer keeps them)"


def test_filled_in_example_loads_the_default_config() -> None:
    """``.env.example`` + the secrets, through compose, equals the code's defaults."""
    env_in = dict(parse_env_file(ENV_EXAMPLE))
    env_in.update(required_env())
    services = load_compose()["services"]
    expected = config_from_env({k: v for k, v in required_env().items() if k.startswith("PV_")})
    for service in APP_SERVICES:
        raw = services[service]["environment"]
        resolved = {k: interpolate(str(v), env_in) for k, v in raw.items()}
        assert config_from_env(resolved) == expected, service
