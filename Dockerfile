# protect-visits image (spec C11): one image, run as `protect-visits worker` or
# `protect-visits web` (docker-compose.yml sets the command per service).
#
# Two stages: the first installs the locked dependencies (uv.lock) and the
# package into /opt/venv with uv; the second is python:3.12-slim with ffmpeg,
# the DejaVu font and that venv, without uv or any build tooling.
#
# uv comes from PyPI at a pinned version rather than from the ghcr.io/astral-sh/uv
# image: the build then needs only Docker Hub and PyPI, which it needs anyway,
# and the pin is the same. It never reaches the final image.

FROM python:3.12-slim AS build

ARG UV_VERSION=0.11.32
RUN pip install --no-cache-dir "uv==${UV_VERSION}"

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1

WORKDIR /src

# Dependencies first, so a code change does not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Then the package itself (not editable: the venv must not point at /src).
COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable


FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# The runtime user. /data and /state are created here and owned by it, so a new
# named volume mounted there starts with that owner.
ARG PV_UID=1032
ARG PV_GID=1032
RUN groupadd --non-unique --gid "${PV_GID}" protect-visits \
    && useradd --non-unique --uid "${PV_UID}" --gid "${PV_GID}" \
        --create-home --home-dir /home/protect-visits --shell /usr/sbin/nologin protect-visits \
    && mkdir -p /data /state \
    && chown "${PV_UID}:${PV_GID}" /data /state

COPY --from=build /opt/venv /opt/venv

# Last, so a new commit only changes this small layer.
ARG PV_BUILD_COMMIT=unknown
ENV PATH=/opt/venv/bin:${PATH} \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PV_BUILD_COMMIT=${PV_BUILD_COMMIT}

USER ${PV_UID}:${PV_GID}
WORKDIR /home/protect-visits

# No config file is baked in: environment mode (PV_* variables) is the default.
# No HEALTHCHECK here: docker-compose.yml defines one per service.
CMD ["protect-visits", "--help"]
