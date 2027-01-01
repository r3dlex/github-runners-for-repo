#!/bin/sh
set -eu
SUPERMAN_ENTRYPOINT='/usr/local/lib/superman/current/src/main.ts'
DEFAULT_DENO_BIN='/usr/local/bin/deno'
deno_exec="${SUPERMAN_DENO_BIN:-$DEFAULT_DENO_BIN}"
if [ ! -x "$deno_exec" ]; then
  printf 'superman: pinned deno runtime is missing or not executable at %s\n' "$deno_exec" >&2
  exit 127
fi
if [ ! -f "$SUPERMAN_ENTRYPOINT" ]; then
  printf 'superman: pinned entrypoint is missing at %s\n' "$SUPERMAN_ENTRYPOINT" >&2
  exit 127
fi
PATH="${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
export PATH
set -- \
  "DENO_NO_UPDATE_CHECK=1" \
  "DENO_NO_PACKAGE_JSON=1" \
  "DENO_NO_PROMPT=1" \
  "$deno_exec" run \
  --no-prompt --no-config --no-lock --no-npm --no-remote \
  --allow-read --allow-write --allow-env --allow-run --allow-net=api.github.com \
  "$SUPERMAN_ENTRYPOINT" "$@"
for _var in \
  PATH HOME TMPDIR USER LOGNAME LANG LC_ALL CI NO_COLOR \
  RUNNER_TEMP RUNNER_NAME RUNNER_OS RUNNER_ARCH \
  GITHUB_ACTIONS GITHUB_EVENT_NAME GITHUB_EVENT_PATH \
  GITHUB_REF GITHUB_REF_NAME GITHUB_REF_TYPE GITHUB_HEAD_REF GITHUB_BASE_REF \
  GITHUB_SHA GITHUB_WORKSPACE GITHUB_REPOSITORY GITHUB_RUN_ID GITHUB_RUN_ATTEMPT \
  HEAD_REF BASE_REF HEAD_SHA BASE_SHA \
  GH_TOKEN GITHUB_TOKEN GH_CONFIG_DIR CLAUDE_CONFIG_DIR \
  ARCHGATE_BIN ARCHGATE_TELEMETRY TRIVY_BIN TRIVY_CACHE_DIR \
  SUPERMAN_DENO_BIN SUPERMAN_NODE_BIN SUPERMAN_APP_ID SUPERMAN_APP_INSTALLATION_ID \
  SUPERMAN_APP_KEY_PATH SUPERMAN_LEG SUPERMAN_WORKFLOW SUPERMAN_JOB \
  SUPERMAN_NIGHTLY_UNCACHED SUPERMAN_COVERAGE_REPORT COVERAGE_MODE
do
  eval 'if [ "${'"$_var"'+x}" = "x" ]; then set -- "'"$_var"'=$'"$_var"'" "$@"; fi'
done
exec /usr/bin/env -i "$@"
