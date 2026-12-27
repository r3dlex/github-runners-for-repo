# CI Rust/Go Profile — extends ci-base
# Adds: Rust (rustup), Go, cargo-deny, golangci-lint
FROM ghcr.io/r3dlex/ci-base:latest

ARG RUST_VERSION=1.83.0
ARG GO_VERSION=1.23.4
ARG CARGO_DENY_VERSION=0.16.0
ARG GOLANGCI_LINT_VERSION=1.62.2

USER root

# Go
RUN curl -fsSL -o /tmp/go.tar.gz \
      "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
    && tar -C /usr/local -xzf /tmp/go.tar.gz \
    && rm /tmp/go.tar.gz \
    && ln -sf /usr/local/go/bin/go /usr/local/bin/go \
    && ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt

USER runner

# Rust via rustup (pinned)
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | \
      sh -s -- -y --default-toolchain ${RUST_VERSION} --profile minimal \
    && . "$HOME/.cargo/env" \
    && cargo install cargo-deny@${CARGO_DENY_VERSION} --locked

# golangci-lint
RUN curl -fsSL -o /tmp/golangci-lint.tar.gz \
      "https://github.com/golangci/golangci-lint/releases/download/v${GOLANGCI_LINT_VERSION}/golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64.tar.gz" \
    && tar -xzf /tmp/golangci-lint.tar.gz -C /tmp \
    && install -m 0755 \
      "/tmp/golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64/golangci-lint" \
      /home/runner/.local/bin/golangci-lint \
    && rm -rf /tmp/golangci-lint*

ENV PATH=/home/runner/.cargo/bin:/usr/local/go/bin:/home/runner/go/bin:$PATH
