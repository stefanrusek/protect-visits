"""C11: the expectations the deployment tests use agree with the spec's 4.1.1 tables.

``c11_deploy`` takes app settings from ``protect_visits.config`` and deployment
settings from its own ``DEPLOY_VARS``; this test reads ``docs/SPEC.md`` so that
neither source can drift from the spec.
"""

from __future__ import annotations

import pytest

from c11_deploy import DEPLOY_VARS, SPEC, Var, app_vars, literal, markdown_table_rows
from protect_visits.config import ConfigError, config_from_env


def _spec_tables() -> list[list[list[str]]]:
    rows = markdown_table_rows(SPEC.read_text(encoding="utf-8"), "#### 4.1.1 Environment variables")
    tables: list[list[list[str]]] = []
    for cells in rows:
        if cells[0] == "Variable":
            tables.append([])
            continue
        tables[-1].append(cells)
    assert len(tables) == 2, "an app table and a deployment table"
    return tables


def _spec_entries(table: list[list[str]]) -> dict[str, str]:
    """Variable -> default cell. Splits the ``PV_UID`` / ``PV_GID`` row."""
    out: dict[str, str] = {}
    for cells in table:
        names = [n.strip().strip("`") for n in cells[0].split("/")]
        defaults = [d.strip() for d in cells[1].split(" / ")] if len(names) > 1 else [cells[1]]
        assert len(defaults) == len(names), cells
        for name, default in zip(names, defaults, strict=True):
            assert name not in out, name
            out[name] = default
    return out


def _check(vars_: tuple[Var, ...], spec: dict[str, str]) -> None:
    assert [v.name for v in vars_] == list(spec), "same variables, same order"
    for var in vars_:
        cell = spec[var.name]
        lit = literal(cell)
        if cell.startswith("required"):
            assert var.required and var.default is None, var.name
        elif lit is not None and "<" not in lit:
            assert var.default == lit, var.name
            assert not var.required, var.name
        else:  # "unset (auto)", "value of ...", a derived URL: no literal default
            assert var.default is None and not var.required, var.name


def test_app_settings_match_the_spec_table() -> None:
    _check(app_vars(), _spec_entries(_spec_tables()[0]))


def test_deployment_settings_match_the_spec_table() -> None:
    _check(DEPLOY_VARS, _spec_entries(_spec_tables()[1]))


@pytest.mark.parametrize("var", [v for v in app_vars() if v.required], ids=lambda v: v.name)
def test_required_app_variables_are_really_required(var: Var) -> None:
    env = {v.name: "x" * 40 for v in app_vars() if v.required}
    env["PV_CF_ACCESS_TEAM_DOMAIN"] = "team.cloudflareaccess.com"
    config_from_env(env)
    del env[var.name]
    with pytest.raises(ConfigError, match=var.name):
        config_from_env(env)
