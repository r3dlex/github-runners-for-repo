# CI Base Image — Foundation for all r3dlex CI profiles
#
# Non-root contract is load-bearing: the runner MUST run as uid 1001.
# Never re-add RUNNER_ALLOW_RUNASROOT or drop the USER directive.
# Base pinned by digest for reproducible builds.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ARG RUNNER_VERSION=2.338.2
ARG RUNNER_SHA256=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
ARG GH_VERSION=2.103.3
ARG GH_SHA256=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
ARG DENO_VERSION=2.1.4
ARG PNPM_VERSION=9.15.0
ARG LEFTHOOK_VERSION=1.10.10
ARG TRIVY_VERSION=0.58.1
ARG BIOME_VERSION=1.9.4
ARG ARCHGATE_VERSION=0.43.0

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# Core system packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git gnupg jq lsb-release software-properties-common \
    unzip zip xz-utils tar bzip2 \
    build-essential pkg-config sudo procps psmisc rsync openssh-client \
    file less vim tree iproute2 netcat-openbsd dnsutils time bc gettext \
    python3 python3-venv python3-dev python3-pip pipx \
    libicu-dev libssl-dev libkrb5-3 zlib1g \
    libffi-dev libsqlite3-dev libyaml-dev libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Node.js 22 + npm
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# pnpm (pinned)
RUN npm install -g pnpm@${PNPM_VERSION} \
    && npm cache clean --force

# GitHub CLI (pinned tarball + SHA-256)
RUN curl -fsSL -o /tmp/gh.tar.gz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
    && echo "${GH_SHA256}  /tmp/gh.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/gh-extract \
    && tar -xzf /tmp/gh.tar.gz -C /tmp/gh-extract \
    && install -o root -g root -m 0755 \
       "/tmp/gh-extract/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.tar.gz /tmp/gh-extract

# uv (Python package manager)
RUN curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin sh

# Deno (pinned)
RUN curl -fsSL -o /tmp/deno.zip \
      "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip" \
    && unzip /tmp/deno.zip -d /usr/local/bin \
    && chmod 0755 /usr/local/bin/deno \
    && rm /tmp/deno.zip

# Lefthook (pinned)
RUN curl -fsSL -o /tmp/lefthook.tar.gz \
      "https://github.com/evilmartians/lefthook/releases/download/v${LEFTHOOK_VERSION}/lefthook_${LEFTHOOK_VERSION}_Linux_x86_64.tar.gz" \
    && tar -xzf /tmp/lefthook.tar.gz -C /tmp \
    && install -o root -g root -m 0755 /tmp/lefthook /usr/local/bin/lefthook \
    && rm -rf /tmp/lefthook /tmp/lefthook.tar.gz

# Trivy (pinned)
RUN curl -fsSL -o /tmp/trivy.tar.gz \
      "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz" \
    && tar -xzf /tmp/trivy.tar.gz -C /tmp trivy \
    && install -o root -g root -m 0755 /tmp/trivy /usr/local/bin/trivy \
    && rm -rf /tmp/trivy /tmp/trivy.tar.gz

# Biome (pinned)
RUN npm install -g @biomejs/biome@${BIOME_VERSION} \
    && npm cache clean --force

# archgate (pinned via npm)
RUN npm install -g @archgate/cli@${ARCHGATE_VERSION} \
    && npm cache clean --force

# Dedicated non-root runner account (uid 1001)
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

COPY shared/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

USER runner
ENV HOME=/home/runner \
    NPM_CONFIG_PREFIX=/home/runner/.npm \
    PATH=/home/runner/.local/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

WORKDIR /home/runner/actions-runner
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
