#!/usr/bin/env bash
# provision-control-runner-label.sh — mark dedicated runners for probe/watch jobs.
#
# Probe and GCP-watch jobs run on [self-hosted, r3dlex-control] so their wait
# does not occupy a Linux build slot. A control runner must NOT carry the
# Linux label: build jobs request Linux, and a runner that has both labels
# would still take build work.
#
# Dry-run by default. Pass --apply to add the label. The token is read from
# GH_TOKEN or GITHUB_TOKEN and is never placed on argv. Busy runners are
# skipped. This script does not install a runner and does not remove Linux.
# Host installation is a separate step and needs the owner's OK.
#
#   GH_TOKEN=... scripts/provision-control-runner-label.sh
#   GH_TOKEN=... scripts/provision-control-runner-label.sh --apply
set -euo pipefail

apply=0
if [ "${1:-}" = "--apply" ]; then
  apply=1
elif [ "${1:-}" != "" ]; then
  echo "unknown argument: $1" >&2
  exit 1
fi

if [ -z "${GH_TOKEN:-${GITHUB_TOKEN:-}}" ]; then
  echo "GH_TOKEN or GITHUB_TOKEN is required" >&2
  exit 2
fi

GITHUB_ORG="${GITHUB_ORG:-r3dlex}" \
GH_API="${GH_API:-https://api.github.com}" \
APPLY="$apply" \
python3 - <<'PY'
import json
import os
import urllib.request

org = os.environ.get("GITHUB_ORG", "r3dlex")
token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
api = os.environ.get("GH_API", "https://api.github.com")
apply = os.environ.get("APPLY") == "1"
label = "r3dlex-control"
headers = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {token}",
    "X-GitHub-Api-Version": "2022-11-28",
}

def call(method: str, url: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request) as response:
        raw = response.read()
    return json.loads(raw) if raw else {}

payload = call("GET", f"{api}/orgs/{org}/actions/runners?per_page=100")
runners = payload.get("runners") or []
if not runners:
    raise SystemExit("no org runners returned")

for runner in runners:
    name = runner.get("name") or ""
    labels = [item.get("name") for item in runner.get("labels") or []]
    if label in labels:
        print(f"{name}: already has {label}")
        continue
    if "Linux" in labels:
        print(f"{name}: has Linux; refuse to add {label}")
        continue
    if runner.get("busy"):
        print(f"{name}: busy; skip")
        continue
    if not apply:
        print(f"{name}: would add {label}")
        continue
    call(
        "POST",
        f"{api}/orgs/{org}/actions/runners/{runner['id']}/labels",
        {"labels": [label]},
    )
    print(f"{name}: added {label}")
PY
