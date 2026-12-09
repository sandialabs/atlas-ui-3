"""Drive two real chat turns through AtlasClient -> LiteLLM -> the mock LLM and
check the request bodies that reached the mock (issue #1275).

Usage: python two_turns.py <mock_url> <expect: on|off>
"""
import asyncio
import json
import sys
import urllib.request
from datetime import timedelta

from atlas import AtlasClient

MOCK_URL, EXPECT = sys.argv[1], sys.argv[2]
failures = []


def check(ok, desc):
    print(("PASSED" if ok else "FAILED") + ": " + desc)
    if not ok:
        failures.append(desc)


def last_request():
    with urllib.request.urlopen(f"{MOCK_URL}/test/last-request") as resp:
        return json.load(resp)


async def main():
    client = AtlasClient()
    first = await client.chat("What is on my calendar?", model="mock-model", quiet=True)
    turn1 = last_request()["messages"]

    # Pretend the first turn happened 40 minutes ago, so the second turn
    # crosses the elapsed-time threshold.
    repo = client._factory.session_repository
    session = await repo.get(first.session_id)
    for msg in session.history.messages:
        msg.timestamp = msg.timestamp - timedelta(minutes=40)
    await repo.update(session)

    await client.chat("And tomorrow?", model="mock-model", session_id=first.session_id, quiet=True)
    turn2 = last_request()["messages"]

    check(turn1[0]["role"] == "system" and turn2[0]["role"] == "system", "both requests start with the system prompt")
    check(turn1[0]["content"] == turn2[0]["content"], "system prompt is byte-identical across turns")
    check("message_time" not in turn1[0]["content"] and "Current Date" not in turn1[0]["content"],
          "system prompt carries no timestamp")

    users1 = [m["content"] for m in turn1 if m["role"] == "user"]
    users2 = [m["content"] for m in turn2 if m["role"] == "user"]
    if EXPECT == "on":
        check(users2[-1].startswith("<message_time>") and users2[-1].endswith("And tomorrow?"),
              "latest user message carries the time tag")
        check("about 40 minutes after the previous user message" in users2[-1],
              "latest user message carries the elapsed-time note after a 40-minute gap")
        # The first turn's user message was rendered from its stored timestamp,
        # which this script moved back 40 minutes, so compare the user text and
        # the tag shape rather than the minute.
        check(users2[0].endswith("\n\nWhat is on my calendar?") and users2[0].startswith("<message_time>"),
              "earlier user message keeps its own time tag")
    else:
        check(all("message_time" not in u for u in users1 + users2),
              "TIME_INJECTION_ENABLED=false sends no time tag")
        check(users2 == ["What is on my calendar?", "And tomorrow?"], "user messages are sent verbatim")

    # Without the backdating the whole first request is a prefix of the second.
    await client.chat("One more?", model="mock-model", session_id=first.session_id, quiet=True)
    turn3 = last_request()["messages"]
    check(turn3[: len(turn2)] == turn2, "the whole previous request is a byte-identical prefix of the next one")


asyncio.run(main())
sys.exit(1 if failures else 0)
