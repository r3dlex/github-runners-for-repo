# Non-root GitHub Actions runner image for the container fleet (x64).
#
# The non-root part is the whole point of this file: the previous image ran
# the runner as root (via RUNNER_ALLOW_RUNASROOT) and the main CI suite
# failed on it (42 failures on the root image vs 0 on this one), while the
# heartbeat's isolation probe (tools/check_runner_isolation.py) went red
# across the tier. Never re-add RUNNER_ALLOW_RUNASROOT or drop the USER
# directive; the fleet depends on it.
#
# Every downloaded archive/binary is pinned by version and SHA-256 matching
# the reviewed .superman/ci/tool-assets.json and provision-host.sh anchors.
# Never bake a GitHub App private key or SUPERMAN_APP_KEY_PATH into runner
# images: CI jobs carry no secrets, and Superman ticket 185 fails closed if
# SUPERMAN_APP_KEY_PATH is present when GITHUB_ACTIONS=true.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ARG RUNNER_VERSION=2.338.2
ARG RUNNER_SHA256=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
ARG GH_VERSION=2.103.3
ARG GH_SHA256=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
ARG NODE_VERSION=26.15.1
ARG NODE_SHA256=382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae
ARG PNPM_VERSION=12.29.0
ARG PNPM_SHA256=a53b536f534d100d1b1d7e7409495910bd52b2014a73156ae1dd463db8b61eaf
ARG UV_VERSION=0.14.0
ARG UV_SHA256=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
ARG DENO_VERSION=2.9.9
ARG DENO_SHA256=96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909
ARG DENO_BINARY_SHA256=db2a5857522380eb5181819a52be76d0d2dec03145873e0da95a322bf9ebd730
ARG LEFTHOOK_VERSION=2.3.3
ARG LEFTHOOK_SHA256=bea48e8c288466c8cd8a4dfbda120ccbab011c69d1b567f799f9f439f1df62f8
ARG TRIVY_VERSION=0.77.0
ARG TRIVY_SHA256=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
ARG BIOME_VERSION=2.6.11
ARG BIOME_SHA256=c94c3ec02725db5bbeef2904990238f0321e8ba7c6a9f98b94f294719b0d3173
ARG ARCHGATE_VERSION=0.63.0
ARG ARCHGATE_SHA256=cafbb67308b06df13a03c6e5409026de9694d2092de439613d5946198fad1cd1
ARG TSRS_VERSION=7.1.0-rc.4
ARG TSRS_SHA256=406ad10d05857e8dcc10ec6db59d8f53d79aa7d6cbee3c97e1e04285954d9a55
ARG TSRS_LINUX_X64_SHA256=0f1fd67ea30981c910091553e8b0861f16b8be08747128cd212907e89d9e01af
ARG SUPERMAN_REPO=r3dlex/superman
ARG SUPERMAN_COMMIT=190605f296d63b7042e2d35393643e226c45730c
ARG SUPERMAN_SOURCE_SHA256=1bdad423fb38ae300b2c7e9fe3f0825fc71efe4c58837e283322cd913a909c7c

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git gnupg gzip jq lsb-release software-properties-common \
    unzip zip xz-utils tar bzip2 \
    build-essential pkg-config sudo procps psmisc rsync openssh-client \
    file less vim tree iproute2 netcat-openbsd dnsutils time bc gettext \
    python3 python3-venv python3-dev python3-pip python3-jsonschema pipx \
    libicu-dev libssl-dev libkrb5-3 zlib1g \
    libffi-dev libsqlite3-dev libyaml-dev libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Node.js 26 + npm from the pinned official archive (matches Superman lock major 26)
RUN curl -fsSL -o /tmp/node.tar.xz \
      "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" \
    && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 --no-same-owner \
    && chown root:root /usr/local /usr/local/bin /usr/local/lib \
    && chmod 0755 /usr/local /usr/local/bin /usr/local/lib \
    && rm /tmp/node.tar.xz \
    && node --version && npm --version

# pnpm standalone binary (pinned + SHA-256)
RUN curl -fsSL -o /tmp/pnpm.tar.gz \
      "https://github.com/pnpm/pnpm/releases/download/v${PNPM_VERSION}/pnpm-linux-x64.tar.gz" \
    && echo "${PNPM_SHA256}  /tmp/pnpm.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/pnpm.tar.gz -C /tmp pnpm \
    && install -o root -g root -m 0755 /tmp/pnpm /usr/local/bin/pnpm \
    && rm -rf /tmp/pnpm /tmp/pnpm.tar.gz \
    && test "$(pnpm --version)" = "${PNPM_VERSION}"

# GitHub CLI (pinned tarball + SHA-256, matching provision-host.sh)
RUN curl -fsSL -o /tmp/gh.tar.gz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
    && echo "${GH_SHA256}  /tmp/gh.tar.gz" | sha256sum -c - \
    && mkdir -p /tmp/gh-extract \
    && tar -xzf /tmp/gh.tar.gz -C /tmp/gh-extract \
    && install -o root -g root -m 0755 \
       "/tmp/gh-extract/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.tar.gz /tmp/gh-extract

# uv and uvx (pinned Astral archive + SHA-256)
RUN curl -fsSL -o /tmp/uv.tar.gz \
      "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz" \
    && echo "${UV_SHA256}  /tmp/uv.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/uv.tar.gz -C /tmp \
    && install -o root -g root -m 0755 /tmp/uv-x86_64-unknown-linux-gnu/uv /usr/local/bin/uv \
    && install -o root -g root -m 0755 /tmp/uv-x86_64-unknown-linux-gnu/uvx /usr/local/bin/uvx \
    && rm -rf /tmp/uv.tar.gz /tmp/uv-x86_64-unknown-linux-gnu

# Checksum-locked Deno matching .superman/ci/tool-assets.json (archive + binary SHA-256)
RUN curl -fsSL -o /tmp/deno.zip \
      "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip" \
    && echo "${DENO_SHA256}  /tmp/deno.zip" | sha256sum -c - \
    && unzip -o /tmp/deno.zip -d /tmp deno \
    && echo "${DENO_BINARY_SHA256}  /tmp/deno" | sha256sum -c - \
    && install -o root -g root -m 0755 /tmp/deno /usr/local/bin/deno \
    && rm -f /tmp/deno /tmp/deno.zip \
    && deno --version

# Lefthook, Trivy, Biome, Archgate, and tsrs
RUN curl -fsSL -o /tmp/lefthook.gz \
      "https://github.com/evilmartians/lefthook/releases/download/v${LEFTHOOK_VERSION}/lefthook_${LEFTHOOK_VERSION}_Linux_x86_64.gz" \
    && echo "${LEFTHOOK_SHA256}  /tmp/lefthook.gz" | sha256sum -c - \
    && gzip -dc /tmp/lefthook.gz > /usr/local/bin/lefthook \
    && chown root:root /usr/local/bin/lefthook && chmod 0755 /usr/local/bin/lefthook \
    && rm /tmp/lefthook.gz \
    && curl -fsSL -o /tmp/trivy.tar.gz \
      "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-64bit.tar.gz" \
    && echo "${TRIVY_SHA256}  /tmp/trivy.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/trivy.tar.gz -C /tmp trivy \
    && install -o root -g root -m 0755 /tmp/trivy /usr/local/bin/trivy \
    && rm -rf /tmp/trivy /tmp/trivy.tar.gz \
    && curl -fsSL -o /tmp/biome \
      "https://github.com/biomejs/biome/releases/download/%40biomejs/biome%40${BIOME_VERSION}/biome-linux-x64" \
    && echo "${BIOME_SHA256}  /tmp/biome" | sha256sum -c - \
    && install -o root -g root -m 0755 /tmp/biome /usr/local/bin/biome \
    && rm /tmp/biome \
    && curl -fsSL -o /tmp/archgate.tar.gz \
      "https://github.com/archgate/cli/releases/download/v${ARCHGATE_VERSION}/archgate-linux-x64.tar.gz" \
    && echo "${ARCHGATE_SHA256}  /tmp/archgate.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/archgate.tar.gz -C /tmp archgate \
    && install -o root -g root -m 0755 /tmp/archgate /usr/local/bin/archgate \
    && rm -rf /tmp/archgate /tmp/archgate.tar.gz \
    && curl -fsSL -o /tmp/tsrs.tgz \
      "https://registry.npmjs.org/tsrs/-/tsrs-${TSRS_VERSION}.tgz" \
    && echo "${TSRS_SHA256}  /tmp/tsrs.tgz" | sha256sum -c - \
    && curl -fsSL -o /tmp/tsrs-linux-x64.tgz \
      "https://registry.npmjs.org/@tsrs/linux-x64-gnu/-/linux-x64-gnu-${TSRS_VERSION}.tgz" \
    && echo "${TSRS_LINUX_X64_SHA256}  /tmp/tsrs-linux-x64.tgz" | sha256sum -c - \
    && mkdir -p /opt/tsrs/node_modules/tsrs /opt/tsrs/node_modules/@tsrs/linux-x64-gnu \
    && tar -xzf /tmp/tsrs.tgz -C /opt/tsrs/node_modules/tsrs --strip-components=1 --no-same-owner \
    && tar -xzf /tmp/tsrs-linux-x64.tgz -C /opt/tsrs/node_modules/@tsrs/linux-x64-gnu --strip-components=1 --no-same-owner \
    && rm -f /tmp/tsrs.tgz /tmp/tsrs-linux-x64.tgz \
    && chmod 0755 /opt/tsrs/node_modules/tsrs/bin/tsrs /opt/tsrs/node_modules/@tsrs/linux-x64-gnu/tsrs \
    && chmod -R a+rX,go-w /opt/tsrs \
    && chown -R root:root /opt/tsrs \
    && ln -s /opt/tsrs/node_modules/tsrs/bin/tsrs /usr/local/bin/tsrs

# Pinned, checksum-verified Superman source archive + startup-neutralized launcher on PATH
RUN curl -fsSL -o /tmp/superman.tar.gz \
      "https://github.com/${SUPERMAN_REPO}/archive/${SUPERMAN_COMMIT}.tar.gz" \
    && echo "${SUPERMAN_SOURCE_SHA256}  /tmp/superman.tar.gz" | sha256sum -c - \
    && mkdir -p /usr/local/lib/superman \
    && tar -xzf /tmp/superman.tar.gz -C /usr/local/lib/superman --no-same-owner \
    && test -f "/usr/local/lib/superman/superman-${SUPERMAN_COMMIT}/src/main.ts" \
    && printf '%s\n' "${SUPERMAN_SOURCE_SHA256}" > "/usr/local/lib/superman/superman-${SUPERMAN_COMMIT}/.superman-source-sha256" \
    && ln -sfn "/usr/local/lib/superman/superman-${SUPERMAN_COMMIT}" /usr/local/lib/superman/current \
    && chmod -R a+rX,go-w "/usr/local/lib/superman/superman-${SUPERMAN_COMMIT}" \
    && chown -R root:root /usr/local/lib/superman \
    && rm -f /tmp/superman.tar.gz

COPY superman-launcher.sh /usr/local/bin/superman
RUN chown root:root /usr/local/bin/superman && chmod 0755 /usr/local/bin/superman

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
COPY colima-entrypoint.sh /usr/local/bin/colima-entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh /usr/local/bin/colima-entrypoint.sh

USER runner
ENV HOME=/home/runner \
    NPM_CONFIG_PREFIX=/home/runner/.npm \
    SUPERMAN_DENO_BIN=/usr/local/bin/deno \
    ARCHGATE_BIN=/usr/local/bin/archgate \
    PATH=/home/runner/.local/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN test "$(id -u)" -eq 1001 \
    && test -x "$SUPERMAN_DENO_BIN" \
    && test -x "$ARCHGATE_BIN" \
    && test -z "${SUPERMAN_APP_KEY_PATH:-}" \
    && test ! -w /usr/local/bin \
    && test ! -w /usr/local/lib \
    && test ! -w /usr/local/bin/deno \
    && test ! -w /usr/local/bin/superman \
    && command -v git \
    && command -v gh \
    && command -v node \
    && command -v pnpm \
    && command -v uv \
    && command -v deno \
    && command -v lefthook \
    && command -v trivy \
    && command -v biome \
    && command -v archgate \
    && command -v tsrs \
    && command -v superman \
    && deno --version \
    && tsrs --version \
    && python3 -c "import jsonschema" \
    && superman --version

WORKDIR /home/runner/actions-runner
ENTRYPOINT ["/usr/local/bin/colima-entrypoint.sh"]
