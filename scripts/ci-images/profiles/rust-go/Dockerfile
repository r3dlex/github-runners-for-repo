# CI Rust/Go profile. Runtime archives are pinned and verified.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ENV CI_IMAGE_PROFILE=rust-go

ARG TARGETARCH
ARG GO_VERSION=1.23.4
ARG GO_SHA256_AMD64=6924efde5de86fe277676e929dc9917d466efa02fb934197bc2eba35d5680971
ARG GO_SHA256_ARM64=16e5017863a7f6071363782b1b8042eb12c6ca4f4cd71528b2123f0a1275b13e
ARG RUST_VERSION=1.83.0
ARG RUST_SHA256_AMD64=b6467a0e8a6c5dca35269785c994e4d80d89754d6c600162cc9146f90c87ee08
ARG RUST_SHA256_ARM64=5f02e00bca65f6eebafe2ac6b1bbdecb5f160f260a9c2231a51ed8d382f0ada0

USER root
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) go_arch=amd64; go_sha="${GO_SHA256_AMD64}" ;; \
      arm64) go_arch=arm64; go_sha="${GO_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/go.tar.gz \
      "https://go.dev/dl/go${GO_VERSION}.linux-${go_arch}.tar.gz"; \
    echo "${go_sha}  /tmp/go.tar.gz" | sha256sum -c -; \
    tar -C /usr/local -xzf /tmp/go.tar.gz; \
    rm /tmp/go.tar.gz; \
    ln -sf /usr/local/go/bin/go /usr/local/bin/go; \
    ln -sf /usr/local/go/bin/gofmt /usr/local/bin/gofmt; \
    go version

RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) rust_target=x86_64-unknown-linux-gnu; rust_sha="${RUST_SHA256_AMD64}" ;; \
      arm64) rust_target=aarch64-unknown-linux-gnu; rust_sha="${RUST_SHA256_ARM64}" ;; \
      *) echo "unsupported arch: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    rust_root="rust-${RUST_VERSION}-${rust_target}"; \
    curl -fsSL -o /tmp/rust.tar.xz \
      "https://static.rust-lang.org/dist/${rust_root}.tar.xz"; \
    echo "${rust_sha}  /tmp/rust.tar.xz" | sha256sum -c -; \
    mkdir -p /tmp/rust-extract; \
    tar -xJf /tmp/rust.tar.xz -C /tmp/rust-extract; \
    cd "/tmp/rust-extract/${rust_root}"; \
    ./install.sh --prefix=/usr/local --disable-ldconfig \
      --components="rustc,rust-std-${rust_target},cargo"; \
    cd /; \
    rm -rf /tmp/rust.tar.xz /tmp/rust-extract; \
    rustc --version; \
    cargo --version; \
    test "$(rustc --version | cut -d' ' -f2)" = "${RUST_VERSION}"; \
    test "$(cargo --version | cut -d' ' -f2)" = "${RUST_VERSION}"

USER runner
ENV PATH=/usr/local/go/bin:/home/runner/go/bin:/home/runner/.local/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
COPY --chown=runner:runner shared/entrypoint.sh /home/runner/.local/bin/entrypoint.sh
RUN chmod 0755 /home/runner/.local/bin/entrypoint.sh
ENTRYPOINT ["/home/runner/.local/bin/entrypoint.sh"]
RUN test "$(id -u)" -eq 1001 \
    && go version \
    && test "$(rustc --version | cut -d' ' -f2)" = "${RUST_VERSION}" \
    && test "$(cargo --version | cut -d' ' -f2)" = "${RUST_VERSION}"
