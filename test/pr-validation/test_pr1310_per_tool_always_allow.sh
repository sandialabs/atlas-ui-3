#!/bin/bash
# Test script for issue #1310: per-tool "Always allow" auto-approval
#
# Test plan:
# - Always allow on a tool's card covers its later calls; a plain Approve, a
#   rejection, or a flag the card did not offer does not.
# - User isolation: another user on the same browser is asked, and the first
#   user's approval is still there when they return.
# - Stale devices: after a removal, a device that reconnects and starts a chat
#   with its old list is asked. A removal reaches a run already in progress.
# - A changed definition asks again and says why, also when it changed while
#   the card was open. One that cannot be read asks.
# - An admin-required tool, a hook escalation and a launched child still ask.
# - A tool's fingerprint changes when its definition or server changes, is read
#   live from the server rather than from the startup copy, and is withheld
#   whenever the definition cannot be established.
# - Storage: both stores, the routes (read and remove only), which store a
#   deployment gets, and migration 007.
# - A server auto-approval logs and meters which choice answered it.
# - Existing server-side auto-approve tests still pass.
# - Frontend: the Always allow button and its exclusions, no list kept or sent
#   by the browser, and the Always allowed tools list in General settings.
#
# Two replicas: test/multireplica/test_always_allow_across_replicas.py, run
# with test/multireplica_tests.sh.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"

if [ -f "$PROJECT_ROOT/.venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$PROJECT_ROOT/.venv/bin/activate"
elif [ -f "$PROJECT_ROOT/../atlas-ui-3/.venv/bin/activate" ]; then
    # A worktree often has no venv of its own. The sibling checkout's
    # editable install is remapped onto this tree below.
    # shellcheck disable=SC1091
    source "$PROJECT_ROOT/../atlas-ui-3/.venv/bin/activate"
fi

export PROJECT_ROOT

python - <<'PY'
import importlib
import os
import pathlib
import sys

root = pathlib.Path(os.environ["PROJECT_ROOT"]).resolve()
finder = None
for entry in list(sys.path):
    if not entry:
        continue
    directory = pathlib.Path(entry)
    if not directory.is_dir():
        continue
    for path in directory.glob("__editable___atlas_chat_*_finder.py"):
        finder = importlib.import_module(path.stem)
        break
    if finder is not None:
        break

mapping = getattr(finder, "MAPPING", None) if finder is not None else None
if mapping and "atlas" in mapping:
    current = pathlib.Path(mapping["atlas"]).resolve().parent
    if current != root:
        old, new = str(current), str(root)
        finder.MAPPING = {k: v.replace(old, new) for k, v in mapping.items()}
        finder.NAMESPACES = {
            k: [p.replace(old, new) for p in paths]
            for k, paths in finder.NAMESPACES.items()
        }
        print(f"remapped editable atlas install {old} -> {new}")

import atlas
installed = pathlib.Path(atlas.__file__).resolve()
if root not in installed.parents:
    print(f"FAILED: atlas resolved to {installed}, expected under {root}")
    sys.exit(1)
print(f"atlas: {installed}")

import pytest

code = pytest.main([
    "-q",
    "-p",
    "no:cacheprovider",
    "atlas/tests/test_always_allow_gate.py",
    "atlas/tests/test_tool_approval_storage.py",
    "atlas/tests/test_tool_definition_fingerprint.py",
    "atlas/tests/test_auto_approve_background.py",
    "atlas/tests/test_run_control_service.py",
])
sys.exit(code)
PY
status=$?

if [ "$status" -eq 0 ] && [ -d "$PROJECT_ROOT/frontend/node_modules" ]; then
    # Node 25+ ships a global localStorage that shadows the test DOM's; CI
    # runs Node 22, where the flag is unknown and must not be passed.
    node_major=$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)
    if [ "$node_major" -ge 25 ]; then
        export NODE_OPTIONS="${NODE_OPTIONS:-} --no-experimental-webstorage"
    fi
    (cd "$PROJECT_ROOT/frontend" && npx vitest run \
        src/test/always-allow-tools.test.jsx \
        src/test/settings-always-allowed-tools.test.jsx \
        src/test/agent-mode-allows-no-tools.test.jsx \
        src/test/tool-approval-message.test.jsx \
        src/test/background-auto-approve.test.jsx)
    status=$?
fi

if [ "$status" -eq 0 ]; then
    echo "PASSED: issue #1310 per-tool Always allow"
else
    echo "FAILED: issue #1310 per-tool Always allow (exit $status)"
fi
exit "$status"
