# CI Node/Deno Profile — extends ci-base
# Adds: TypeScript, tsx, esbuild, tsrs for Node/Deno workloads
FROM ghcr.io/r3dlex/ci-base:latest

ARG TYPESCRIPT_VERSION=5.7.2
ARG TSX_VERSION=4.19.2
ARG ESBUILD_VERSION=0.24.0
ARG TSR_VERSION=0.2.0

USER root

# TypeScript ecosystem tools
RUN npm install -g \
      typescript@${TYPESCRIPT_VERSION} \
      tsx@${TSX_VERSION} \
      esbuild@${ESBUILD_VERSION} \
    && npm cache clean --force

# tsrs (TypeScript runner)
RUN npm install -g tsrs@${TSR_VERSION} \
    && npm cache clean --force

USER runner
