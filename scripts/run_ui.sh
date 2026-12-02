#!/usr/bin/env bash
# Launch the BPL1 binary plate compression comparison window.
# Usage: bash scripts/run_ui.sh [extra plateweb args...]
#   e.g. bash scripts/run_ui.sh --port 9000 --open
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
cd "${ROOT_DIR}"

export PYTHONPATH="${ROOT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -u -m plateweb --host 127.0.0.1 --port 8765 "$@"
