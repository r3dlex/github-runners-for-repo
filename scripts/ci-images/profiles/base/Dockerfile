# CI base image — foundation for all ci-* profiles (ARCH-007).
# The runtime is deliberately non-root (uid 1001). Every downloaded binary is
# pinned by version and SHA-256; a missing or mismatched artifact fails the build.
FROM ubuntu:24.04@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09

ENV CI_IMAGE_PROFILE=base

ARG TARGETARCH
ARG RUNNER_VERSION=2.338.2
ARG RUNNER_SHA256_AMD64=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
ARG RUNNER_SHA256_ARM64=670adb2f268fe21dcbb58b3db0e0aa9d5b3bddfe2c651481336e561ff86de945
ARG GH_VERSION=2.103.3
ARG GH_SHA256_AMD64=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
ARG GH_SHA256_ARM64=ee32df2323c8847f5fac6cb6b4b69ca75828e9329a8f22f677021f7b3306ce63
ARG NODE_VERSION=26.15.1
ARG NODE_SHA256_AMD64=382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae
ARG NODE_SHA256_ARM64=47740c479c839dec174bfffccda8207540211c4d33031759fa168472f2fa6420
ARG PNPM_VERSION=12.29.0
ARG PNPM_SHA256_AMD64=a53b536f534d100d1b1d7e7409495910bd52b2014a73156ae1dd463db8b61eaf
ARG PNPM_SHA256_ARM64=62da1af9a1f23233c9871b5501cfc5ba380d985f9e584018871314d7359780e2
ARG UV_VERSION=0.14.0
ARG UV_SHA256_AMD64=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9
ARG UV_SHA256_ARM64=8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef
ARG DENO_VERSION=2.9.9
ARG DENO_SHA256_AMD64=96d071a7efe3104f3aab665ea4cfd7be8268a9b0e1ecdb4648b0108da91dd909
ARG DENO_SHA256_ARM64=038787cef2029b4c8260abfea17bbfd7b7af2d62e023d4d629d0006848c36df1
ARG LEFTHOOK_VERSION=2.3.3
ARG LEFTHOOK_SHA256_AMD64=bea48e8c288466c8cd8a4dfbda120ccbab011c69d1b567f799f9f439f1df62f8
ARG LEFTHOOK_SHA256_ARM64=d36fc356dc23507eff3f414906fa14a6a2c4a5a869ca2db971fcdf6d40150a20
ARG TRIVY_VERSION=0.77.0
ARG TRIVY_SHA256_AMD64=c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
ARG TRIVY_SHA256_ARM64=fd74c0251b136a68532f1cdbe38c3a52c2da1b4f11b0b81f643babfbc36ca595
ARG BIOME_VERSION=2.6.11
ARG BIOME_SHA256_AMD64=c94c3ec02725db5bbeef2904990238f0321e8ba7c6a9f98b94f294719b0d3173
ARG BIOME_SHA256_ARM64=d79702c12ec362865d8865a0ab4932797bb337bf3ab71377180bd7a174a0057e
ARG ARCHGATE_VERSION=0.63.0
ARG ARCHGATE_SHA256_AMD64=cafbb67308b06df13a03c6e5409026de9694d2092de439613d5946198fad1cd1
ARG ARCHGATE_SHA256_ARM64=df4947b90150fe5e19fc6eb636892e61ece6a0af279a485163c09577ae30d08a

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git gzip jq unzip xz-utils tar bzip2 \
    build-essential pkg-config sudo procps psmisc rsync openssh-client \
    file less vim tree iproute2 netcat-openbsd dnsutils time bc gettext \
    python3 python3-venv python3-dev python3-pip pipx \
    libicu-dev libssl-dev libkrb5-3 zlib1g \
    libffi-dev libsqlite3-dev libyaml-dev libxml2-dev libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

# Node.js, including npm, from the pinned official archive.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) node_arch=x64; node_sha="${NODE_SHA256_AMD64}" ;; \
      arm64) node_arch=arm64; node_sha="${NODE_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/node.tar.xz \
      "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-${node_arch}.tar.xz"; \
    echo "${node_sha}  /tmp/node.tar.xz" | sha256sum -c -; \
    tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1; \
    rm /tmp/node.tar.xz; \
    node --version; npm --version

# pnpm's standalone release binary, pinned and verified per architecture.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) pnpm_arch=x64; pnpm_sha="${PNPM_SHA256_AMD64}" ;; \
      arm64) pnpm_arch=arm64; pnpm_sha="${PNPM_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/pnpm.tar.gz \
      "https://github.com/pnpm/pnpm/releases/download/v${PNPM_VERSION}/pnpm-linux-${pnpm_arch}.tar.gz"; \
    echo "${pnpm_sha}  /tmp/pnpm.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/pnpm.tar.gz -C /tmp pnpm; \
    install -o root -g root -m 0755 /tmp/pnpm /usr/local/bin/pnpm; \
    rm -rf /tmp/pnpm /tmp/pnpm.tar.gz; \
    pnpm --version; \
    test "$(pnpm --version)" = "${PNPM_VERSION}"

# GitHub CLI, with the same trust anchors as the host provisioning.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) gh_sha="${GH_SHA256_AMD64}" ;; \
      arm64) gh_sha="${GH_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/gh.tar.gz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${TARGETARCH}.tar.gz"; \
    echo "${gh_sha}  /tmp/gh.tar.gz" | sha256sum -c -; \
    mkdir -p /tmp/gh-extract; \
    tar -xzf /tmp/gh.tar.gz -C /tmp/gh-extract; \
    install -o root -g root -m 0755 \
      "/tmp/gh-extract/gh_${GH_VERSION}_linux_${TARGETARCH}/bin/gh" /usr/local/bin/gh; \
    rm -rf /tmp/gh.tar.gz /tmp/gh-extract; \
    gh --version

# uv and uvx, from the pinned Astral archive.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) uv_target=x86_64; uv_sha="${UV_SHA256_AMD64}" ;; \
      arm64) uv_target=aarch64; uv_sha="${UV_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/uv.tar.gz \
      "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${uv_target}-unknown-linux-gnu.tar.gz"; \
    echo "${uv_sha}  /tmp/uv.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/uv.tar.gz -C /tmp; \
    install -o root -g root -m 0755 \
      "/tmp/uv-${uv_target}-unknown-linux-gnu/uv" /usr/local/bin/uv; \
    install -o root -g root -m 0755 \
      "/tmp/uv-${uv_target}-unknown-linux-gnu/uvx" /usr/local/bin/uvx; \
    rm -rf /tmp/uv.tar.gz "/tmp/uv-${uv_target}-unknown-linux-gnu"; \
    uv --version

# Deno.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) deno_target=x86_64-unknown-linux-gnu; deno_sha="${DENO_SHA256_AMD64}" ;; \
      arm64) deno_target=aarch64-unknown-linux-gnu; deno_sha="${DENO_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/deno.zip \
      "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-${deno_target}.zip"; \
    echo "${deno_sha}  /tmp/deno.zip" | sha256sum -c -; \
    unzip -o /tmp/deno.zip -d /usr/local/bin; \
    chmod 0755 /usr/local/bin/deno; \
    rm /tmp/deno.zip; \
    deno --version

# Lefthook publishes a gzip-compressed binary, not a tarball.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) lefthook_arch=x86_64; lefthook_sha="${LEFTHOOK_SHA256_AMD64}" ;; \
      arm64) lefthook_arch=arm64; lefthook_sha="${LEFTHOOK_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/lefthook.gz \
      "https://github.com/evilmartians/lefthook/releases/download/v${LEFTHOOK_VERSION}/lefthook_${LEFTHOOK_VERSION}_Linux_${lefthook_arch}.gz"; \
    echo "${lefthook_sha}  /tmp/lefthook.gz" | sha256sum -c -; \
    gzip -dc /tmp/lefthook.gz > /usr/local/bin/lefthook; \
    chmod 0755 /usr/local/bin/lefthook; \
    rm /tmp/lefthook.gz; \
    lefthook version

# Trivy.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) trivy_arch=64bit; trivy_sha="${TRIVY_SHA256_AMD64}" ;; \
      arm64) trivy_arch=ARM64; trivy_sha="${TRIVY_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/trivy.tar.gz \
      "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-${trivy_arch}.tar.gz"; \
    echo "${trivy_sha}  /tmp/trivy.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/trivy.tar.gz -C /tmp trivy; \
    install -o root -g root -m 0755 /tmp/trivy /usr/local/bin/trivy; \
    rm -rf /tmp/trivy /tmp/trivy.tar.gz; \
    trivy --version

# Biome's standalone binary avoids a moving npm optional-dependency tree.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) biome_arch=x64; biome_sha="${BIOME_SHA256_AMD64}" ;; \
      arm64) biome_arch=arm64; biome_sha="${BIOME_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/biome \
      "https://github.com/biomejs/biome/releases/download/%40biomejs/biome%40${BIOME_VERSION}/biome-linux-${biome_arch}"; \
    echo "${biome_sha}  /tmp/biome" | sha256sum -c -; \
    install -o root -g root -m 0755 /tmp/biome /usr/local/bin/biome; \
    rm /tmp/biome; \
    biome --version

# Archgate has an upstream x64 archive and an approved org-published arm64 archive.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) \
        archgate_url="https://github.com/archgate/cli/releases/download/v${ARCHGATE_VERSION}/archgate-linux-x64.tar.gz"; \
        archgate_sha="${ARCHGATE_SHA256_AMD64}" ;; \
      arm64) \
        archgate_url="https://github.com/r3dlex/superman/releases/download/archgate-v${ARCHGATE_VERSION}-linux-arm64/archgate-linux-arm64.tar.gz"; \
        archgate_sha="${ARCHGATE_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/archgate.tar.gz "${archgate_url}"; \
    echo "${archgate_sha}  /tmp/archgate.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/archgate.tar.gz -C /tmp archgate; \
    install -o root -g root -m 0755 /tmp/archgate /usr/local/bin/archgate; \
    rm -rf /tmp/archgate /tmp/archgate.tar.gz; \
    archgate --version

# Dedicated non-root runner account (uid 1001 matches the fleet contract).
RUN useradd --create-home --uid 1001 --shell /bin/bash runner

# Official actions/runner, pinned and verified independently per architecture.
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) runner_arch=x64; runner_sha="${RUNNER_SHA256_AMD64}" ;; \
      arm64) runner_arch=arm64; runner_sha="${RUNNER_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    mkdir -p /home/runner/actions-runner \
      /home/runner/.local/bin /home/runner/.npm/bin; \
    curl -fsSL -o /tmp/runner.tar.gz \
      "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-${runner_arch}-${RUNNER_VERSION}.tar.gz"; \
    echo "${runner_sha}  /tmp/runner.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/runner.tar.gz \
      -C /home/runner/actions-runner; \
    rm /tmp/runner.tar.gz; \
    cd /home/runner/actions-runner; \
    ./bin/installdependencies.sh; \
    rm -rf /var/lib/apt/lists/*; \
    chown -R runner:runner /home/runner

COPY shared/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

USER runner
ENV HOME=/home/runner \
    NPM_CONFIG_PREFIX=/home/runner/.npm \
    ARCHGATE_BIN=/usr/local/bin/archgate \
    PATH=/home/runner/.local/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

# Fail the image build if the runtime identity or any required tool is absent.
RUN test "$(id -u)" -eq 1001 \
    && test -x "$ARCHGATE_BIN" \
    && command -v git \
    && command -v gh \
    && command -v node \
    && command -v pnpm \
    && command -v uv \
    && command -v deno \
    && command -v lefthook \
    && command -v trivy \
    && command -v biome \
    && command -v archgate

WORKDIR /home/runner/actions-runner
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
