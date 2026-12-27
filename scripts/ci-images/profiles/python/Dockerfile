# CI Python Profile — extends ci-base
# Adds: Python 3.12, pytest, ruff, mypy via uv
FROM ghcr.io/r3dlex/ci-base:latest

ARG PYTHON_VERSION=3.12
ARG PYTEST_VERSION=8.3.4
ARG RUFF_VERSION=0.8.4
ARG MYPY_VERSION=1.13.0

USER root

# Python 3.12 (specific version)
RUN apt-get update && apt-get install -y --no-install-recommends \
      python${PYTHON_VERSION} \
      python${PYTHON_VERSION}-dev \
      python${PYTHON_VERSION}-venv \
    && rm -rf /var/lib/apt/lists/* \
    && update-alternatives --install /usr/bin/python3 python3 /usr/bin/python${PYTHON_VERSION} 1

USER runner

# Install Python tools via uv
RUN uv tool install pytest@${PYTEST_VERSION} \
    && uv tool install ruff@${RUFF_VERSION} \
    && uv tool install mypy@${MYPY_VERSION}
