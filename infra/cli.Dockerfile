# syntax=docker/dockerfile:1.29@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
# check=error=true
FROM python:3.15-alpine@sha256:f45f653bdb4fe612ace86462b88f185fbcd54d2a000bff80be87fc09e1605732 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /uvx /bin/

WORKDIR /app

ENV UV_SYSTEM_PYTHON=1
ENV UV_PROJECT_ENVIRONMENT=/usr/local

ARG UV_PARAMS="--only-group default --only-group llms --only-group cli"
ARG PROJECT_MODE

RUN apk add --no-cache \
    build-base \
    cmake \
    pkgconfig \
    linux-headers

# Install dependencies to system Python
RUN --mount=type=cache,target=/root/.cache/uv,id=uv-${PROJECT_MODE} \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=packages/polarsen-cli/pyproject.toml,target=packages/polarsen-cli/pyproject.toml \
    uv sync --locked --no-install-workspace --no-dev ${UV_PARAMS}

# Copy project files
COPY pyproject.toml uv.lock ./
COPY packages/polarsen-cli/pyproject.toml packages/polarsen-cli/pyproject.toml

# Install the project to system Python
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev ${UV_PARAMS}

FROM rg.fr-par.scw.cloud/polarsen/psql:18-alpine@sha256:5c0145c3dc720b22bb3cea7463272088714f8dcd07ea96d56cbd1d8f6a4b3779 AS pg
FROM python:3.15-alpine@sha256:f45f653bdb4fe612ace86462b88f185fbcd54d2a000bff80be87fc09e1605732 AS main

ARG version
ENV VERSION=$version
ARG PROJECT_MODE
ENV PROJECT_MODE=$PROJECT_MODE

RUN addgroup user && \
    adduser -s /bin/bash -D -G user user

# Install runtime dependencies that psql needs
RUN apk add --no-cache \
    libedit \
    krb5-libs \
    openldap

COPY --from=builder /usr/local/lib/python3.15/site-packages/ /usr/local/lib/python3.15/site-packages/
COPY --from=builder /usr/local/bin/ /usr/local/bin/
# PG client
COPY --from=pg /usr/local/bin/psql /usr/local/bin/psql
COPY --from=pg /usr/local/bin/dropdb /usr/local/bin/dropdb
COPY --from=pg /usr/local/bin/createdb /usr/local/bin/createdb
COPY --from=pg /usr/local/lib/libpq.* /usr/local/lib/

WORKDIR /
COPY polarsen/ polarsen/
COPY sql/ sql/

USER user

# Not as root: root repairs a broken urllib3 at startup and hides it, see #95
RUN python -c "from padwan_ai import GeminiClient, GrokClient, MistralClient, OpenAIClient" && \
    python -m polarsen --help > /dev/null

ENTRYPOINT ["python", "-m", "polarsen"]

