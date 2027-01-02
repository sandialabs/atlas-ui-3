"""Always allow is one list per user for the whole deployment (issue #1310).

The approvals are rows in the shared PostgreSQL and every call reads them, so
a tool allowed through one replica is covered on the other, and a removal
through either one reaches the next call everywhere. No replica, session or
browser holds a copy that could bring a removed tool back.
"""

from harness.cluster import directive
from harness.ws_client import WsClient, chat_frame

TOOL = "atlas_sleep"
API = "/api/tool-approvals"


def _is(*types):
    return lambda frame: frame.get("type") in types


def _finished(frame):
    return frame.get("type") == "run_status" and frame["run"]["status"] == "completed"


def _start(tab, label, **extra):
    """Begin a turn that calls the tool once; returns its run_started frame."""
    tab.send({**chat_frame(directive(label), [TOOL]), **extra})
    return tab.recv_until(_is("run_started"), 30)


def _answer(request, **answer):
    return {
        "type": "tool_approval_response",
        **{k: request.get(k) for k in ("tool_call_id", "invocation_id", "run_id", "conversation_id", "arguments")},
        **answer,
    }


def _card_or_result(tab):
    """What the tool call did first: ask, or finish without asking."""
    return tab.recv_until(_is("tool_approval_request", "tool_complete"), 30)


def _tools(cluster, replica, user):
    status, body = cluster.call(replica, "GET", API, user=user)
    assert status == 200 and body["available"] is True, (status, body)
    return [tool["tool_name"] for tool in body["tools"]]


def test_a_choice_made_through_one_replica_holds_and_ends_on_both(cluster):
    user, other = cluster.new_user(), cluster.new_user()
    runs = []
    try:
        with WsClient(cluster.a, user) as on_a, WsClient(cluster.b, user) as on_b:
            # The call runs on A. The user answers it in a tab connected to B.
            runs.append(_start(on_a, "first")["run_id"])
            request = on_a.recv_until(_is("tool_approval_request"), 30)
            assert request["can_always_allow"] is True, request
            on_b.send(_answer(request, approved=True, always_allow=True))
            # B, which took the answer, saves it and tells the tab that gave it.
            kept = on_b.recv_until(_is("tool_always_allow_result"), 30)
            assert kept["saved"] is True, kept
            on_a.recv_until(_finished, 30)
            for replica in (cluster.a, cluster.b):
                assert _tools(cluster, replica, user) == [TOOL]
                assert _tools(cluster, replica, other) == []

            # B runs it without asking.
            runs.append(_start(on_b, "covered")["run_id"])
            assert _card_or_result(on_b)["type"] == "tool_complete"
            on_b.recv_until(_finished, 30)

        # Someone else is asked, on either replica.
        with WsClient(cluster.b, other) as others_tab:
            runs.append(_start(others_tab, "other")["run_id"])
            assert _card_or_result(others_tab)["type"] == "tool_approval_request"

        status, body = cluster.call(cluster.b, "DELETE", f"{API}/{TOOL}", user=user)
        assert (status, body) == (200, {"removed": 1})

        # A device that still has the old list connects to A and starts a chat.
        with WsClient(cluster.a, user) as stale:
            stale.send({"type": "auto_approve_tools", "enabled": False, "tool_names": [TOOL]})
            runs.append(_start(stale, "stale", auto_approve_tools=False,
                               auto_approve_tool_names=[TOOL])["run_id"])
            asked = _card_or_result(stale)
            assert asked["type"] == "tool_approval_request", asked
            assert _tools(cluster, cluster.a, user) == []
    finally:
        for run_id in runs:
            cluster.cancel_everywhere(run_id)


def test_a_removal_reaches_a_run_already_on_the_other_replica(cluster):
    user = cluster.new_user()
    run_id = None
    try:
        with WsClient(cluster.a, user) as tab:
            tab.send(chat_frame(directive("long", sleep=3, steps=3), [TOOL]))
            run_id = tab.recv_until(_is("run_started"), 30)["run_id"]
            request = tab.recv_until(_is("tool_approval_request"), 30)
            tab.send(_answer(request, approved=True, always_allow=True))
            assert tab.recv_until(_is("tool_always_allow_result"), 30)["saved"] is True
            # The first call is still sleeping: the next one has not been checked.
            assert cluster.call(cluster.b, "DELETE", API, user=user) == (200, {"removed": 1})
            tab.recv_until(_is("tool_complete"), 30)
            assert _card_or_result(tab)["type"] == "tool_approval_request"
    finally:
        if run_id:
            cluster.cancel_everywhere(run_id)
