#!/usr/bin/env bash
# Only the CI job may provision disposable loop devices. No device path argument.
set -euo pipefail
cd -- "$(dirname -- "$0")"
exec python3 f6_runner.py "$@"
