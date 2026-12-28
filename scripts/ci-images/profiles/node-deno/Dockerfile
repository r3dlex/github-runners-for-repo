# CI Node/Deno profile. BASE_IMAGE is required so a direct build cannot
# silently reuse a stale base; the build script supplies the selected reference.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ENV CI_IMAGE_PROFILE=node-deno

ARG TYPESCRIPT_VERSION=5.7.2
ARG TSX_VERSION=4.19.2
ARG ESBUILD_VERSION=0.24.0

USER root
COPY profiles/node-deno/package.json profiles/node-deno/package-lock.json /opt/node-deno/
# The locked optional @esbuild/linux-* packages carry the binaries. Disable
# lifecycle scripts so esbuild cannot download an unrecorded fallback binary.
RUN npm ci --prefix /opt/node-deno --ignore-scripts --no-audit --no-fund \
    && npm cache clean --force

USER runner
ENV PATH=/opt/node-deno/node_modules/.bin:/home/runner/.local/bin:/home/runner/.npm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
COPY --chown=runner:runner shared/entrypoint.sh /home/runner/.local/bin/entrypoint.sh
RUN chmod 0755 /home/runner/.local/bin/entrypoint.sh
ENTRYPOINT ["/home/runner/.local/bin/entrypoint.sh"]
RUN test "$(id -u)" -eq 1001 \
    && test "$(tsc --version)" = "Version ${TYPESCRIPT_VERSION}" \
    && tsx --version | grep -F "tsx v${TSX_VERSION}" \
    && test "$(esbuild --version)" = "${ESBUILD_VERSION}"
