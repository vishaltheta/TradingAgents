#!/usr/bin/env bash
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
echo "Note: delegating to canonical runner at ${REPO_ROOT}/run_pipeline.sh" >&2
exec "${REPO_ROOT}/run_pipeline.sh" "$@"
