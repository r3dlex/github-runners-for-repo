#!/usr/bin/env bash
# enable-x64-overflow-labels.sh — add r3dlex-org to idle x64-5..8 runners.
#
# Label mutation does not restart the runner process. Dry-run by default.
# Never removes labels. Never touches runners outside the x64-5..8 set.
# Busy runners are skipped so a label change cannot race a live job.
# The token is read from the environment and never passed on argv.
#
#   GH_TOKEN=... ./scripts/enable-x64-overflow-labels.sh           # dry-run
#   GH_TOKEN=... ./scripts/enable-x64-overflow-labels.sh --apply
set -euo pipefail

apply=0
if [ "${1:-}" = "--apply" ]; then
  apply=1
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
wanted = {f"r3dlex-linux-x64-{n}" for n in range(5, 9)}
headers = {
    "Accept": "application/vnd.github+json",
    "Authorization": f"Bearer {token}",
    "X-GitHub-Api-Version": "2022-11-28",
}

def request(method: str, url: str, data: bytes | None = None):
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as response:
        body = response.read()
        return json.loads(body) if body else {}

runners = []
page = 1
while True:
    payload = request("GET", f"{api}/orgs/{org}/actions/runners?per_page=100&page={page}")
    batch = payload.get("runners") or []
    runners.extend(batch)
    if len(batch) < 100:
        break
    page += 1

matched = [runner for runner in runners if runner.get("name") in wanted]
missing = sorted(wanted - {runner.get("name") for runner in matched})
if missing:
    print("missing runners:", ", ".join(missing), file=__import__("sys").stderr)

for runner in matched:
    labels = [label.get("name") for label in runner.get("labels") or []]
    name = runner["name"]
    runner_id = runner["id"]
    if runner.get("busy"):
        print(f"{name}: busy; skip")
        continue
    if "r3dlex-org" in labels:
        print(f"{name}: already has r3dlex-org")
        continue
    print(f"{name}: add r3dlex-org (current: {','.join(sorted(labels))})")
    if not apply:
        continue
    request(
        "POST",
        f"{api}/orgs/{org}/actions/runners/{runner_id}/labels",
        data=json.dumps({"labels": ["r3dlex-org"]}).encode(),
    )
    print(f"{name}: labelled")

if not apply:
    print("dry-run only; re-run with --apply to add the label")
PY
