#!/usr/bin/env bash
set -euo pipefail

# Minimal SSH forced-command entrypoint for GitHub Actions CD.
exec sudo -n /usr/local/bin/x2bili-update --ci
