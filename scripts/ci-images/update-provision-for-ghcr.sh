#!/usr/bin/env bash
# update-provision-for-ghcr.sh — Guide for updating provision-colima-ci.sh to pull from ghcr.io
# This script documents the changes needed to use pre-built images from GitHub Container Registry

set -euo pipefail

echo "=== Updates needed for provision-colima-ci.sh ==="
echo ""
echo "1. Replace the docker build section with docker pull from ghcr.io:"
echo "   # Old:"
echo "   #   docker build -t github-runners-for-repo-linux-x64:${RUNNER_VERSION}-nonroot -f colima-ci/Dockerfile colima-ci/"
echo "   # New:"
echo "   #   docker pull ghcr.io/r3dlex/ci-${PROFILE:-base}:latest"
echo "   #   docker tag ghcr.io/r3dlex/ci-${PROFILE:-base}:latest github-runners-for-repo-linux-x64:${RUNNER_VERSION}-nonroot"
echo ""
echo "2. Add ghcr.io login before pulling (one-time per host):"
echo "   #   echo \"$GITHUB_PAT\" | docker login ghcr.io -u $GITHUB_USER --password-stdin"
echo ""
echo "3. Add PROFILE environment variable support:"
echo "   #   PROFILE=${PROFILE:-base}  # base, node-deno, python, rust-go"
echo ""
echo "4. Update image reference in container creation:"
echo "   #   Change IMAGE_name to use the pulled/tagged image"