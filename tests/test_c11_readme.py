"""C11: the README's deployment section and its variable tables."""

from __future__ import annotations

import re

from c11_deploy import README, all_vars, literal, markdown_table_rows


def _text() -> str:
    return README.read_text(encoding="utf-8")


def _rows() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for cells in markdown_table_rows(_text(), "## Environment variables"):
        if cells[0] == "Variable":
            continue
        name = literal(cells[0])
        assert name is not None, cells
        assert name not in out, f"{name} listed twice"
        assert len(cells) == 3 and cells[2], f"{name}: needs a one-line description"
        out[name] = cells
    return out


def test_lists_every_variable_once() -> None:
    assert set(_rows()) == {v.name for v in all_vars()}


def test_defaults_match() -> None:
    rows = _rows()
    for var in all_vars():
        cell = rows[var.name][1]
        if var.required:
            assert cell.startswith("required"), var.name
        elif var.default is not None:
            assert literal(cell) == var.default, var.name
        else:
            assert cell.startswith("blank"), var.name


def test_deploy_section_steps() -> None:
    text = _text()
    assert "## Deploy with Portainer" in text
    section = text.split("## Deploy with Portainer", 1)[1].split("\n## ", 1)[0]
    top_steps = re.findall(r"^(\d+)\. ", section, re.MULTILINE)
    assert top_steps == [str(n) for n in range(1, 8)]
    sub_steps = re.findall(r"^   (\d+)\. ", section, re.MULTILINE)
    assert sub_steps == [str(n) for n in range(1, 6)]
    for needle in (
        "docker-compose.yml",
        "refs/heads/main",
        "/volume1/docker/protect-visits",
        "http://web:8000",
        "openssl rand -hex 32",
        "protect-visits check-protect",
        "/hooks/protect/<PV_WEBHOOK_SECRET>",
        "PV_DEPLOY_NONCE",
        "View Only",
        "leave Authentication off",
    ):
        assert needle in section, needle


def test_required_variables_named_in_step_3() -> None:
    section = _text().split("## Deploy with Portainer", 1)[1]
    step3 = section.split("\n3. ", 1)[1].split("\n4. ", 1)[0]
    for var in all_vars():
        if var.required:
            assert f"`{var.name}`" in step3, var.name


def test_check_protect_and_vapid_notes() -> None:
    text = _text()
    assert "## Check the Protect connection" in text
    section = text.split("## Check the Protect connection", 1)[1].split("\n## ", 1)[0]
    assert "Console" in section and "protect-visits check-protect" in section
    assert "pull request" in section
    assert re.search(r"generated on first start.*`state` volume", text, re.DOTALL)
