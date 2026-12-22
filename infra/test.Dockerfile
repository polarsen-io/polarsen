# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# check=error=true
FROM python:3.15-alpine@sha256:f45f653bdb4fe612ace86462b88f185fbcd54d2a000bff80be87fc09e1605732 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /uvx /bin/

# Install system packages as root
RUN apk add --no-cache \
    build-base \
    cmake \
    pkgconfig \
    linux-headers \
    libpq libpq-dev

ARG UV_PARAMS="--only-group default  --only-group dev --only-group api --only-group telegram"

WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv,id=uv-tests \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=packages/polarsen-cli/pyproject.toml,target=packages/polarsen-cli/pyproject.toml \
    uv sync --locked --no-install-workspace ${UV_PARAMS}

COPY pyproject.toml uv.lock /app/
COPY packages/polarsen-cli/pyproject.toml /app/packages/polarsen-cli/pyproject.toml

# Install the project to system Python
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked ${UV_PARAMS}

# Place executables in the environment at the front of the path
ENV PATH="/app/.venv/bin:$PATH"

CMD []
ENTRYPOINT []
