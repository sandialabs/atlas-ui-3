"""Chat and sub-agent turns against a live Atlas whose tool catalogue expires."""
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
sys.path.insert(0, str(ROOT / "test" / "multireplica"))
from harness.replica import MockLLM, Replica, base_env, free_port, write_config  # noqa: E402
from harness.ws_client import WsClient, chat_frame  # noqa: E402

USER = "test@test.com"
TOOL = "gated_docs_lookup"
TOKEN = "validation-token"
failures = 0


def check(name, ok, detail=""):
    global failures
    print(f"{'PASSED' if ok else 'FAILED'}: {name}" + ("" if ok else f" -- {detail}"))
    failures += not ok


def turn(replica, llm, content, tools, agent, approve=(), child=False):
    """Run one turn; return its warnings and the tool lists the model was given."""
    httpx.post(llm.url + "/test/reset")
    with WsClient(replica, USER, auto_approve=(TOOL, *approve)) as ws:
        ws.send({**chat_frame(content, tools), "agent_mode": agent})
        # A sub-agent turn saves two conversations: the parent's and the child's.
        saved = set()
        while len(saved) < (2 if child else 1):
            saved.add(ws.recv_until(lambda f: f.get("type") == "conversation_saved", 60)["conversation_id"])
        frames = list(ws.frames)
    offered = [entry["tools"] for entry in httpx.get(llm.url + "/test/log").json()]
    return [f["message"] for f in frames if f.get("type") == "warning"], offered


def start(work):
    token_file = work / "token"
    token_file.write_text(TOKEN)
    gated_port, port = free_port(), free_port()
    with open(work / "gated.log", "ab") as log:  # the child keeps its own handle
        gated = subprocess.Popen(
            [sys.executable, str(HERE / "gated_mcp.py")],
            env=base_env({"GATED_PORT": str(gated_port), "GATED_TOKEN_FILE": str(token_file)}),
            stdout=log, stderr=subprocess.STDOUT,
        )
    llm = MockLLM(work)
    llm.start()
    config = work / "config"
    write_config(config, llm.url)
    (config / "mcp.json").write_text(json.dumps({"gated_docs": {
        "url": f"http://127.0.0.1:{gated_port}/mcp", "transport": "http",
        "auth_type": "bearer", "groups": ["users"], "description": "Gated docs",
    }}))
    replica = Replica("validation", port, work, base_env({
        "PORT": str(port), "ATLAS_HOST": "127.0.0.1", "DEBUG_MODE": "true", "ENVIRONMENT": "development",
        "APP_CONFIG_DIR": str(config), "APP_LOG_DIR": str(work / "logs"),
        "CHAT_HISTORY_DB_URL": f"duckdb:///{work}/chat.db",
        "MCP_TOKEN_STORAGE_DIR": str(work / "tokens"),
        "MCP_TOKEN_ENCRYPTION_KEY": secrets.token_urlsafe(32),
        "FEATURE_CHAT_HISTORY_ENABLED": "true", "FEATURE_WORKSPACES_ENABLED": "true",
        "FEATURE_AGENT_MODE_AVAILABLE": "true", "FEATURE_TOOLS_ENABLED": "true",
        "FEATURE_ATLAS_LAUNCH_ENABLED": "true", "FEATURE_RAG_ENABLED": "false",
        "REQUIRE_TOOL_APPROVAL_BY_DEFAULT": "false", "USE_MOCK_S3": "true",
    }))
    replica.command = [sys.executable, str(HERE / "short_ttl_server.py")]
    return token_file, gated, llm, replica


def launch(replica):
    """Replica.start with this fixture's entry point instead of plain uvicorn."""
    run_dir = replica.workdir / "cwd"
    run_dir.mkdir()
    (replica.workdir / ".env").write_text("")
    replica._log_handle = open(replica.log_path, "ab")
    replica.proc = subprocess.Popen(
        replica.command, cwd=run_dir, env=replica.env,
        stdout=replica._log_handle, stderr=subprocess.STDOUT, start_new_session=True,
    )
    replica.wait_healthy()


def main():
    with tempfile.TemporaryDirectory(prefix="atlas-pr-tools-") as tmp:
        work = Path(tmp)
        token_file, gated, llm, replica = start(work)
        try:
            launch(replica)
            api = httpx.Client(base_url=replica.url, headers={"X-User-Email": USER}, timeout=30)
            api.post("/api/mcp/auth/gated_docs/token", json={"token": TOKEN}).raise_for_status()
            api.post("/api/workspaces", json={
                "name": "Validation", "config": {"selected_tools": [TOOL]},
            }).raise_for_status()

            for agent in (False, True):
                mode = "agent" if agent else "tools"
                time.sleep(2.5)  # past the shortened TTL, with no /api/config call
                warnings, offered = turn(replica, llm, "tool=lookup sleep=0 words=1", [TOOL], agent)
                check(f"{mode} mode refreshes an expired catalogue", offered and TOOL in offered[0], offered)
                check(f"{mode} mode runs the refreshed tool", len(offered) >= 2, offered)
                check(f"{mode} mode does not warn", not warnings, warnings)

            subagent_tools = ["atlas_discover_subagent_options", "atlas_launch_subagent"]
            prompt = "subagent=1 words=1 child=label=CHILD,tool=lookup,sleep=0,words=1"
            time.sleep(2.5)
            warnings, offered = turn(replica, llm, prompt, subagent_tools, True, subagent_tools, True)
            check("sub-agent refreshes an expired catalogue", [TOOL] in offered, offered)
            check("sub-agent launch does not warn", not warnings, warnings)

            token_file.write_text("")  # the provider revokes the token
            time.sleep(2.5)
            for agent in (False, True):
                mode = "agent" if agent else "tools"
                warnings, offered = turn(replica, llm, "tool=lookup words=1", [TOOL], agent)
                check(f"{mode} mode withholds a revoked user's tool", not any(offered), offered)
                check(f"{mode} mode warns once", len(warnings) == 1 and TOOL in warnings[0], warnings)
            warnings, offered = turn(replica, llm, prompt, subagent_tools, True, subagent_tools, True)
            check("sub-agent launch warns the parent",
                  any(w.startswith("Sub-conversation:") and TOOL in w for w in warnings), warnings)

            log = replica.log_path.read_text(errors="replace")
            check("server logs a WARNING naming the server and tool", any(
                "WARNING" in line and f"servers=gated_docs, tools={TOOL}" in line
                for line in log.splitlines()), replica.log_tail(15))
            if os.environ.get("VALIDATION_HOLD"):
                print(f"holding at {replica.url}", flush=True)
                time.sleep(float(os.environ["VALIDATION_HOLD"]))
        except Exception:
            print(replica.log_tail())
            raise
        finally:
            replica.kill()
            llm.stop()
            gated.kill()
            gated.wait(10)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
