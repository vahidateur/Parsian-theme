#!/usr/bin/env bash
#
# Thin wrapper around the strict Python production-package validator.
#
# Usage:
#   bash tools/validate-packages.sh [dist-dir]
#
# The validator is deterministic and non-interactive; it never prompts.

set -euo pipefail

DIST="${1:-dist}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

exec python3 "${SCRIPT_DIR}/validate_packages.py" "$DIST"
