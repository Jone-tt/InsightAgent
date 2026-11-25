#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ -n "${ADVENTUREWORKS_DUMP:-}" ]]; then
  uv run --no-sync python -m ingest.seed_data adventureworks --dump "$ADVENTUREWORKS_DUMP"
elif [[ -n "${ADVENTUREWORKS_SOURCE_DIR:-}" ]]; then
  uv run --no-sync python -m ingest.seed_data adventureworks --source-dir "$ADVENTUREWORKS_SOURCE_DIR"
else
  uv run --no-sync python -m ingest.seed_data adventureworks
fi
