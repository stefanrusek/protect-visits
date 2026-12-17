"""C11: static checks of the Dockerfile and .dockerignore (the image itself is built in CI)."""

from __future__ import annotations

import re

from c11_deploy import DEPLOY_VARS, DOCKERFILE, ROOT, load_compose
from protect_visits.config import RenderConfig

DEPLOY = {v.name: v.default for v in DEPLOY_VARS}


def _instructions() -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) with continuation lines joined and comments dropped."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    joined = re.sub(r"\\\n", " ", text)
    out: list[tuple[str, str]] = []
    for line in joined.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        word, _, rest = line.partition(" ")
        out.append((word.upper(), " ".join(rest.split())))
    return out


def _final_stage() -> list[tuple[str, str]]:
    ins = _instructions()
    last_from = max(i for i, (word, _) in enumerate(ins) if word == "FROM")
    return ins[last_from:]


def test_final_stage_is_python_312_slim() -> None:
    word, args = _final_stage()[0]
    assert word == "FROM" and args == "python:3.12-slim"
    for w, a in _instructions():
        if w == "FROM":
            assert a.startswith("python:3.12-slim"), a


def test_ffmpeg_and_font_installed_lean() -> None:
    runs = [a for w, a in _final_stage() if w == "RUN"]
    apt = next(r for r in runs if "apt-get install" in r)
    assert "--no-install-recommends" in apt
    assert re.search(r"\bffmpeg\b", apt) and "fonts-dejavu-core" in apt
    assert "rm -rf /var/lib/apt/lists/*" in apt
    # fonts-dejavu-core ships the font the renderer is configured with.
    assert RenderConfig().overlay_font == "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


def test_locked_dependencies() -> None:
    runs = [a for w, a in _instructions() if w == "RUN"]
    syncs = [r for r in runs if "uv sync" in r]
    assert syncs and all("--frozen" in r and "--no-dev" in r for r in syncs)
    assert any("--no-editable" in r for r in syncs)
    assert re.search(r"uv==\$\{UV_VERSION\}|uv==\d", " ".join(runs))
    assert re.search(r"ARG UV_VERSION=\d+\.\d+\.\d+$", DOCKERFILE.read_text(), re.MULTILINE)
    copies = [a for w, a in _instructions() if w == "COPY"]
    assert any("uv.lock" in c for c in copies)


def test_user_build_args_and_directories() -> None:
    final = _final_stage()
    args = {a.split("=")[0]: a.split("=", 1)[1] for w, a in final if w == "ARG" and "=" in a}
    for name in ("PV_UID", "PV_GID", "PV_BUILD_COMMIT"):
        assert args[name] == DEPLOY[name], name
    run = " ".join(a for w, a in final if w == "RUN")
    assert "mkdir -p /data /state" in run
    assert 'chown "${PV_UID}:${PV_GID}" /data /state' in run
    assert ("USER", "${PV_UID}:${PV_GID}") in final
    env = " ".join(a for w, a in final if w == "ENV")
    assert "PV_BUILD_COMMIT=${PV_BUILD_COMMIT}" in env
    assert "/opt/venv/bin" in env


def test_no_healthcheck_no_config_no_entrypoint() -> None:
    words = [w for w, _ in _instructions()]
    assert "HEALTHCHECK" not in words, "compose defines one per service"
    assert "ENTRYPOINT" not in words, "compose's command is the full protect-visits command"
    assert "VOLUME" not in words
    for w, a in _instructions():
        if w in ("COPY", "ADD"):
            assert "config" not in a.split()[0], "no config file baked in"
    # compose runs "protect-visits <service>", found on PATH from the venv.
    for name in ("worker", "web"):
        assert load_compose()["services"][name]["command"][0] == "protect-visits"


def test_dockerignore_keeps_secrets_and_junk_out() -> None:
    lines = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    for pattern in (".git", ".env*", ".venv", "tests"):
        assert pattern in lines, pattern
    for needed in ("src", "pyproject.toml", "uv.lock", "README.md"):
        assert needed not in lines, needed
