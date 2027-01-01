#!/usr/bin/env bash
# Bazel smoke test: the workspace resolves and the hermetic test runner starts.
set -euo pipefail
if [[ -z "${TEST_SRCDIR:-}" ]]; then
  echo "TEST_SRCDIR is unset: this script must run under bazel test" >&2
  exit 1
fi
echo "bazel smoke ok on $(uname -s)/$(uname -m)"
