#!/usr/bin/env bash
set -euo pipefail

# Minimal SSH forced-command entrypoint for GitHub Actions CD.
PROJECT_DIR="__PROJECT_DIR__"
exec sudo -n env "PROJECT_DIR=${PROJECT_DIR}" /usr/local/bin/x2bili-update --ci
