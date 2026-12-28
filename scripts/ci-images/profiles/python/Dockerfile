# CI Python profile. Python and tools are installed as the non-root user.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ENV CI_IMAGE_PROFILE=python

ARG PYTHON_VERSION=3.12.8
ARG PYTEST_VERSION=8.3.4
ARG RUFF_VERSION=0.8.4
ARG MYPY_VERSION=1.13.0

USER runner
RUN mkdir -p /home/runner/ci-python
COPY --chown=runner:runner profiles/python/pyproject.toml profiles/python/uv.lock /home/runner/ci-python/
ENV UV_PROJECT_ENVIRONMENT=/home/runner/ci-python/.venv \
    PATH=/home/runner/.local/bin:/home/runner/ci-python/.venv/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
WORKDIR /home/runner/ci-python
RUN uv python install "${PYTHON_VERSION}" --default \
    && uv sync --locked
COPY --chown=runner:runner shared/entrypoint.sh /home/runner/.local/bin/entrypoint.sh
RUN chmod 0755 /home/runner/.local/bin/entrypoint.sh
ENTRYPOINT ["/home/runner/.local/bin/entrypoint.sh"]
RUN test -O "${UV_PROJECT_ENVIRONMENT}" \
    && test "$(id -u)" -eq 1001 \
    && test "$(command -v python)" = "/home/runner/.local/bin/python" \
    && test "$(command -v python3)" = "/home/runner/.local/bin/python3" \
    && test "$(python --version 2>&1)" = "Python ${PYTHON_VERSION}" \
    && test "$(python3 --version 2>&1)" = "Python ${PYTHON_VERSION}" \
    && test "$(pytest --version | cut -d' ' -f2)" = "${PYTEST_VERSION}" \
    && test "$(ruff --version | cut -d' ' -f2)" = "${RUFF_VERSION}" \
    && test "$(mypy --version | cut -d' ' -f2)" = "${MYPY_VERSION}"
