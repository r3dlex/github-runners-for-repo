# Non-root GitHub Actions runner image for the container fleet (x64).
#
# The non-root part is the whole point of this file: the previous image ran
# the runner as root (RUNNER_ALLOW_RUNASROOT=1) and the main CI suite
# failed on it (42 failures on the root image vs 0 on this one), while the
# heartbeat's isolation probe (tools/check_runner_isolation.py) went red
# across the tier. Never re-add RUNNER_ALLOW_RUNASROOT or drop the USER
# directive; the fleet depends on it.
# Base pinned by digest (the multi-arch index, 2026-12-20) so a rebuild is the
# same image; bump the digest deliberately together with the runner version.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ARG RUNNER_VERSION=2.338.2
# SHA-256 of the tarball below, from the v2.338.2 release notes. Bumping the
# version without bumping the hash fails the build instead of shipping an
# unverified runner.
ARG RUNNER_SHA256=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
ARG GH_VERSION=2.103.3
# SHA-256 of gh_<version>_linux_amd64.tar.gz, matching the pinned trust anchor
# in github_runners_for_repo/scripts/provision-host.sh (and
# github_runners_for_repo/scripts/gh_2.103.3_checksums.txt). Bumping GH_VERSION
# without bumping GH_SHA256 fails the build.
ARG GH_SHA256=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git gnupg jq lsb-release software-properties-common \
    unzip zip xz-utils tar bzip2 \
    build-essential pkg-config sudo procps psmisc rsync openssh-client \
    file less vim tree iproute2 netcat-openbsd dnsutils time bc gettext \
    python3 python3-venv python3-dev python3-pip pipx \
    libicu-dev libssl-dev libkrb5-3 zlib1g \
    libffi-dev libsqlite3-dev libyaml-dev libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22 + npm (matches the repo's NODE_MAJOR default)
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI (pinned tarball + SHA-256, matching provision-host.sh)
RUN curl -fsSL -o /tmp/gh.tar.gz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
    && echo "${GH_SHA256}  /tmp/gh.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/gh-extract \
    && tar -xzf /tmp/gh.tar.gz -C /tmp/gh-extract \
    && install -o root -g root -m 0755 \
       "/tmp/gh-extract/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.tar.gz /tmp/gh-extract

# uv
RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh

# Dedicated non-root runner account (uid 1001 matches upstream tarball and mac-mini/gcp-control)
RUN useradd --create-home --uid 1001 --shell /bin/bash runner

# Official actions/runner
RUN mkdir -p /home/runner/actions-runner /home/runner/.local/bin /home/runner/.npm/bin \
    && curl -fsSL -o /tmp/runner.tar.gz \
       "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz" \
    && echo "${RUNNER_SHA256}  /tmp/runner.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/runner.tar.gz -C /home/runner/actions-runner \
    && rm /tmp/runner.tar.gz \
    && cd /home/runner/actions-runner && ./bin/installdependencies.sh \
    && rm -rf /var/lib/apt/lists/* \
    && chown -R runner:runner /home/runner

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

USER runner
ENV HOME=/home/runner \
    NPM_CONFIG_PREFIX=/home/runner/.npm \
    PATH=/home/runner/.local/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

WORKDIR /home/runner/actions-runner
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
