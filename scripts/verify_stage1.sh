#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
uv run --no-sync python -m scripts.verify_stage1
