# syntax=docker/dockerfile:1.28@sha256:bb22d9815c728170f72750f4e5b0d672e06176142e1d602c7e66c050100b7e5b
# check=error=true
FROM ghcr.io/astral-sh/uv:python3.13-alpine@sha256:63b8fa4be2338728034164eb6c067a363fdbb3234fa79b64c83545317b7feec1 AS builder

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
    uv sync --locked --no-install-project --no-dev ${UV_PARAMS}

# Copy project files
COPY pyproject.toml uv.lock ./

# Install the project to system Python
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev ${UV_PARAMS}

FROM rg.fr-par.scw.cloud/polarsen/psql:18-alpine@sha256:5c0145c3dc720b22bb3cea7463272088714f8dcd07ea96d56cbd1d8f6a4b3779 AS pg
FROM python:3.13-alpine@sha256:7984cf56ceaddebe4fefeb75d64000b9f45d8b77b11a09b24524da6cdc3af0c8 AS main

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

COPY --from=builder /usr/local/lib/python3.13/site-packages/ /usr/local/lib/python3.13/site-packages/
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

ENTRYPOINT ["python", "-m", "polarsen"]

