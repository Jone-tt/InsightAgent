#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ $# -ne 1 ]]; then
  printf 'Usage: %s /path/to/financial.sqlite\n' "$0" >&2
  exit 2
fi

uv run --no-sync python -m ingest.seed_data bird-financial --sqlite "$1" --replace
