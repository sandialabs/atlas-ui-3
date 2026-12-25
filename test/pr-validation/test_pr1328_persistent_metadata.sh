#!/bin/bash
# Test script for issue #1328 / PR: persistent conversation and message metadata.
#
# Exercises the real code paths against a temporary DuckDB (and SQLite for the
# Alembic migration), nothing is mocked below the LLM provider:
#   1. an agent turn is simulated with several LLM invocations in a
#      usage_scope (agent steps, a failed call), tool rows recorded through
#      ToolCallRecorder, attach_turn_usage, then saved via ConversationRepository
#   2. message columns, per-invocation breakdown, tool-row timing/linking,
#      conversation totals
#   3. a legacy conversation reads as unknown (null), never zero
#   4. feedback survives a re-save; pin/archive; file associations; export
#   5. the incognito rule (no file associations for an incognito prefix)
#   6. an old DuckDB file gains the new nullable columns at startup
#   7. alembic upgrade head / downgrade 006 on a temporary SQLite file
#   8. the two new pytest files
#   9. the multi-replica harness (this change touches chat/service.py)
# All databases live under a mktemp dir.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

GREEN='\033[0;32m'
RED='\033[0;31m'
NC='\033[0m'
PASSED=0
FAILED=0

print_result() {
    if [ "$1" -eq 0 ]; then
        echo -e "${GREEN}PASSED${NC}: $2"; PASSED=$((PASSED + 1))
    else
        echo -e "${RED}FAILED${NC}: $2"; FAILED=$((FAILED + 1))
    fi
}
print_header() { echo ""; echo "=========================================="; echo "$1"; echo "=========================================="; }

cd "$PROJECT_ROOT" || exit 1
source .venv/bin/activate
export PYTHONPATH="$PROJECT_ROOT"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

print_header "Agent turn -> persisted metadata (DuckDB)"
DB="$WORK/chat.db" python - <<'PY'
import asyncio, os, sys, uuid
from atlas.application.chat.utilities.tool_history import ToolCallRecorder
from atlas.domain.messages.message_usage import attach_turn_usage
from atlas.domain.messages.models import ConversationHistory, Message, MessageRole
from atlas.modules.chat_history import ConversationRepository, get_session_factory, init_database
from atlas.modules.llm.usage_tracking import UsageSink, record_invocation, set_agent_step, usage_scope

OWNER, OTHER = "owner@example.com", "other@example.com"
init_database(f"duckdb:///{os.environ['DB']}")
repo = ConversationRepository(get_session_factory())

def usage(p=None, c=None, cached=None):
    u = {"prompt_tokens": p, "completion_tokens": c}
    if cached is not None:
        u["prompt_tokens_details"] = {"cached_tokens": cached}
    return u

def as_rows(history):
    out = []
    for m in history.messages:
        d = m.to_dict()
        d["message_type"] = (m.metadata or {}).get("message_type", "chat")
        out.append(d)
    return out

async def agent_turn():
    history = ConversationHistory()
    history.add_message(Message(role=MessageRole.USER, content="analyze the file"))
    pre = {m.id for m in history.messages}
    sink = UsageSink()
    recorder = ToolCallRecorder(None)
    with usage_scope(sink):
        set_agent_step(1)
        record_invocation(usage(100, 10, cached=50), model="m1", provider="prov", latency_ms=100,
                          time_to_first_token_ms=40, finish_reason="tool_calls")
        await recorder({"type": "tool_start", "tool_call_id": "c1", "tool_name": "srv_t", "arguments": {}})
        await recorder({"type": "tool_complete", "tool_call_id": "c1", "tool_name": "srv_t",
                        "success": True, "result": "ok"})
        set_agent_step(2)
        record_invocation(None, model="m1", provider="prov", latency_ms=5, status="error", error_type="Timeout")
        record_invocation(usage(200, 30), model="m1", provider="prov", latency_ms=300,
                          time_to_first_token_ms=60, finish_reason="stop")
        set_agent_step(None)
    recorder.flush(history)
    reply = Message(role=MessageRole.ASSISTANT, content="done")
    history.add_message(reply)
    attach_turn_usage(history.messages, pre, sink)
    return history, reply

history, reply = asyncio.run(agent_turn())
rows = as_rows(history)
assert repo.save_conversation("c1", OWNER, "t", "m1", rows, metadata={"agent_mode": True},
                              user_oid="11111111-2222-3333-4444-555555555555")

conv = repo.get_conversation("c1", OWNER)
msgs = conv["messages"]
final = next(m for m in msgs if m["role"] == "assistant")
u = final["usage"]
assert u["model"] == "m1" and u["provider"] == "prov", u
assert (u["input_tokens"], u["output_tokens"], u["cached_tokens"]) == (300, 40, 50), u
assert u["reasoning_tokens"] is None, u            # never reported: unknown, not 0
assert u["llm_calls"] == 3 and u["latency_ms"] == 405 and u["time_to_first_token_ms"] == 40, u
assert u["finish_reason"] == "stop" and u["status"] == "completed", u
inv = final["metadata"]["llm_usage"]["invocations"]
assert [i["agent_step"] for i in inv] == [1, 2, 2] and len({i["invocation_id"] for i in inv}) == 3, inv
assert inv[1]["status"] == "error" and inv[1]["input_tokens"] is None, inv[1]
assert conv["usage"]["input_tokens"] == 300 and conv["usage"]["llm_calls"] == 3, conv["usage"]
assert conv["user_oid"] == "11111111-2222-3333-4444-555555555555"
tool = next(m for m in msgs if (m.get("metadata") or {}).get("message_type") == "tool_call")["metadata"]
assert tool["started_at"] and tool["completed_at"] and isinstance(tool["duration_ms"], int), tool
assert tool["llm_invocation_id"] == inv[0]["invocation_id"], tool
assert tool["response_message_id"] == final["id"], tool
print("agent turn: columns, invocations, tool linkage, totals OK")

# usage view: owner only, no message content
view = repo.get_conversation_usage("c1", OWNER)
assert view["usage"]["llm_calls"] == 3 and all("content" not in m for m in view["messages"])
assert repo.get_conversation_usage("c1", OTHER) is None
print("usage view OK")

# legacy conversation: no llm_usage -> unknown
legacy = [{"id": str(uuid.uuid4()), "role": "user", "content": "q", "message_type": "chat"},
          {"id": str(uuid.uuid4()), "role": "assistant", "content": "a", "message_type": "chat"}]
assert repo.save_conversation("legacy", OWNER, "old", "m1", legacy)
lc = repo.get_conversation("legacy", OWNER)
assert all(m["usage"] is None for m in lc["messages"])
assert all(v is None for v in lc["usage"].values()), lc["usage"]
assert lc["pinned"] is False and lc["archived"] is False and lc["files"] == []
print("legacy conversation is unknown (null), not zero OK")

# feedback carried over a re-save, owner scoped, exported
assert repo.record_message_feedback("c1", final["id"], OWNER, -1, "wrong citation")
assert not repo.record_message_feedback("c1", final["id"], OTHER, 1)
history.add_message(Message(role=MessageRole.USER, content="follow up"))
assert repo.save_conversation("c1", OWNER, "t", "m1", as_rows(history), metadata={"agent_mode": True})
again = next(m for m in repo.get_conversation("c1", OWNER)["messages"] if m["id"] == final["id"])
assert again["feedback"]["rating"] == -1 and again["feedback"]["comment"] == "wrong citation"
assert again["usage"]["input_tokens"] == 300
print("feedback carry-over OK")

# pin / archive keep updated_at; chat saves keep the state
before = repo.get_conversation("c1", OWNER)["updated_at"]
st = repo.set_conversation_state("c1", OWNER, pinned=True, archived=True)
assert st["pinned"] and st["archived"]
assert repo.get_conversation("c1", OWNER)["updated_at"] == before
assert [c["id"] for c in repo.list_conversations(OWNER, archived=False)] == ["legacy"]
assert [c["id"] for c in repo.list_conversations(OWNER, archived=True)] == ["c1"]
assert repo.set_conversation_state("c1", OTHER, pinned=False) is None
assert repo.save_conversation("c1", OWNER, "t", "m1", as_rows(history), metadata={"agent_mode": True})
assert repo.get_conversation("c1", OWNER)["archived"] is True
print("pin/archive OK")

# files: associated once, removed with the conversation
prompt_id = rows[0]["id"]
files = [{"filename": "a.csv", "file_key": "users/o/a.csv", "content_type": "text/csv",
          "size_bytes": 12, "source": "user", "message_id": prompt_id}]
assert repo.save_conversation("c1", OWNER, "t", "m1", as_rows(history), metadata={"agent_mode": True}, files=files)
assert repo.save_conversation("c1", OWNER, "t", "m1", as_rows(history), metadata={"agent_mode": True}, files=files)
fs = repo.get_conversation("c1", OWNER)["files"]
assert len(fs) == 1 and fs[0]["filename"] == "a.csv" and fs[0]["message_id"] == prompt_id, fs
print("file associations OK")

# export carries everything
exp = {c["id"]: c for c in repo.export_all_conversations(OWNER)}
ec = exp["c1"]
assert ec["files"] and ec["user_oid"] and ec["archived"] is True
efinal = next(m for m in ec["messages"] if m["id"] == final["id"])
assert efinal["usage"]["llm_calls"] == 3 and efinal["feedback"]["rating"] == -1
assert exp["legacy"]["usage"]["input_tokens"] is None
print("export OK")

assert repo.delete_conversation("c1", OWNER)
assert repo.get_conversation("c1", OWNER) is None
PY
print_result $? "agent turn persisted, queried, exported"

print_header "Incognito prefix: no file associations"
python - <<'PY'
from types import SimpleNamespace
from atlas.domain.messages.conversation_files import conversation_file_refs

ctx = {"files": {"a.txt": {"key": "users/o/a.txt", "size": 3, "content_type": "text/plain", "source": "user"}}}
session = SimpleNamespace(context=ctx)
msgs = []
assert conversation_file_refs(session, msgs, 2) == [], "incognito prefix must associate nothing"
print("incognito rule OK")
PY
print_result $? "incognito sessions record no file associations"

print_header "Existing DuckDB file gains the new columns at startup"
OLD="$WORK/old.db" python - <<'PY'
import os
import duckdb
path = os.environ["OLD"]
con = duckdb.connect(path)
con.execute("CREATE TABLE conversations (id VARCHAR PRIMARY KEY, user_email VARCHAR NOT NULL, title VARCHAR, "
            "model VARCHAR, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL, "
            "message_count INTEGER NOT NULL, metadata_json VARCHAR)")
con.execute("CREATE TABLE conversation_messages (id VARCHAR PRIMARY KEY, conversation_id VARCHAR NOT NULL, "
            "role VARCHAR NOT NULL, content VARCHAR NOT NULL, timestamp TIMESTAMPTZ NOT NULL, "
            "sequence_number INTEGER NOT NULL, metadata_json VARCHAR)")
con.execute("INSERT INTO conversations VALUES ('old','u@example.com','t','m',now(),now(),1,NULL)")
con.execute("INSERT INTO conversation_messages VALUES ('m1','old','user','hi',now(),0,NULL)")
con.close()

from atlas.modules.chat_history import ConversationRepository, get_session_factory, init_database
init_database(f"duckdb:///{path}")
repo = ConversationRepository(get_session_factory())
conv = repo.get_conversation("old", "u@example.com")
assert conv and conv["messages"][0]["content"] == "hi"
assert conv["usage"]["input_tokens"] is None and conv["pinned"] is False
assert repo.save_conversation("old", "u@example.com", "t", "m", [
    {"id": "11111111-1111-1111-1111-111111111111", "role": "user", "content": "hi", "message_type": "chat"},
    {"id": "22222222-2222-2222-2222-222222222222", "role": "assistant", "content": "yo", "message_type": "chat"},
])
print("DuckDB upgrade in place OK")
PY
print_result $? "old DuckDB file upgraded and still readable and writable"

print_header "Alembic migration 007 (SQLite)"
SQLITE_URL="sqlite:///$WORK/mig.db" python - <<'PY'
import os
from datetime import datetime, timezone
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from atlas.modules.chat_history.schema_migration import default_alembic_ini

url = os.environ["SQLITE_URL"]
os.environ["CHAT_HISTORY_DB_URL"] = url
cfg = Config(str(default_alembic_ini()))
engine = create_engine(url)

def run(action, rev):
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        action(cfg, rev)

run(command.upgrade, "006")
now = datetime.now(timezone.utc)
with engine.begin() as conn:
    conn.execute(text("INSERT INTO conversations (id, user_email, title, model, created_at, updated_at, message_count) "
                      "VALUES ('c1','u@example.com','t','m',:n,:n,1)"), {"n": now})
    conn.execute(text("INSERT INTO conversation_messages (id, conversation_id, role, content, timestamp, sequence_number) "
                      "VALUES ('m1','c1','user','hi',:n,0)"), {"n": now})
run(command.upgrade, "head")
insp = inspect(engine)
assert "conversation_files" in insp.get_table_names()
assert {"user_oid", "pinned_at", "archived_at", "llm_call_count"} <= {c["name"] for c in insp.get_columns("conversations")}
assert {"input_tokens", "feedback_rating", "llm_model"} <= {c["name"] for c in insp.get_columns("conversation_messages")}
with engine.connect() as conn:
    assert tuple(conn.execute(text("SELECT llm_call_count, total_input_tokens FROM conversations")).one()) == (None, None)
    assert tuple(conn.execute(text("SELECT input_tokens, feedback_rating FROM conversation_messages")).one()) == (None, None)
print("upgrade head: additive, no backfill OK")
run(command.downgrade, "006")
insp = inspect(engine)
assert "conversation_files" not in insp.get_table_names()
assert "user_oid" not in {c["name"] for c in insp.get_columns("conversations")}
with engine.connect() as conn:
    assert conn.execute(text("SELECT content FROM conversation_messages")).scalar() == "hi"
print("downgrade 006: data kept OK")
engine.dispose()
PY
print_result $? "alembic upgrade head / downgrade 006"

print_header "New pytest files"
(cd "$PROJECT_ROOT/atlas" && PYTHONPATH=.. python -m pytest tests/test_message_usage_1328.py tests/test_conversation_metadata_1328.py -q 2>&1 | tail -5)
print_result "${PIPESTATUS[0]}" "test_message_usage_1328.py and test_conversation_metadata_1328.py"

print_header "Multi-replica harness (service.py changed)"
bash test/multireplica_tests.sh
print_result $? "multi-replica harness"

echo ""
echo "Passed: $PASSED | Failed: $FAILED"
[ $FAILED -eq 0 ] && exit 0 || exit 1
