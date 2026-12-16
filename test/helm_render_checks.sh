#!/bin/bash
# Offline checks of the Helm chart in deploy/helm: `helm lint --strict` and
# `helm template` over the supported configurations (no cluster contacted),
# asserting security defaults, shared-state wiring and render-time guards.
# CI runs it on the host because the hermetic test image has no helm.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v helm >/dev/null 2>&1; then
    echo "FAILED: helm 3 is required (https://helm.sh/docs/intro/install/)"
    exit 1
fi
# PyYAML: the system python3 on CI runners ships it; otherwise borrow it
# through uv (never pip) so the check needs no project environment.
if python3 -c 'import yaml' >/dev/null 2>&1; then
    exec python3 "$SCRIPT_DIR/helm_render_checks.py"
elif command -v uv >/dev/null 2>&1; then
    exec uv run --no-project --with pyyaml python3 "$SCRIPT_DIR/helm_render_checks.py"
fi
echo "FAILED: python3 has no PyYAML and uv is not available to provide it"
exit 1
