"""Opt-in token listeners on the run registry (feeds A2A token streaming)."""
from atlas.application.chat.runs import RunRegistry, RunStatus

OWNER = "owner@example.com"


def _registry():
    registry = RunRegistry()
    record = registry.start(conversation_id="conv-1", user_email=OWNER, run_id="run-1")
    return registry, record


def test_listener_sees_each_token_after_the_replay_buffer_is_updated():
    registry, record = _registry()
    seen = []

    def listener(token, is_first, is_last):
        seen.append((token, is_first, is_last, record.stream.text()))

    registry.add_token_listener("run-1", listener)
    registry.note_stream_token("run-1", "Hel", True, False)
    registry.note_stream_token("run-1", "lo", False, False)
    registry.note_stream_token("run-1", "", False, True)
    assert seen == [("Hel", True, False, "Hel"), ("lo", False, False, "Hello"),
                    ("", False, True, "")]


def test_unsubscribe_stops_delivery_and_is_idempotent():
    registry, _ = _registry()
    seen = []
    off = registry.add_token_listener("run-1", lambda *a: seen.append(a))
    registry.note_stream_token("run-1", "a", True, False)
    off()
    off()
    registry.note_stream_token("run-1", "b", False, False)
    assert [a[0] for a in seen] == ["a"]


def test_a_failing_listener_never_breaks_the_run_or_other_listeners():
    registry, record = _registry()
    good = []

    def bad(*_):
        raise RuntimeError("boom")

    registry.add_token_listener("run-1", bad)
    registry.add_token_listener("run-1", lambda *a: good.append(a[0]))
    registry.note_stream_token("run-1", "x", True, False)
    registry.note_stream_token("run-1", "y", False, False)
    assert good == ["x", "y"]
    assert record.stream.text() == "xy"


def test_a_listener_may_unsubscribe_itself_while_being_called():
    registry, _ = _registry()
    seen = []
    holder = {}

    def once(token, *_):
        seen.append(token)
        holder["off"]()

    holder["off"] = registry.add_token_listener("run-1", once)
    registry.note_stream_token("run-1", "a", True, False)
    registry.note_stream_token("run-1", "b", False, False)
    assert seen == ["a"]


def test_listeners_are_per_run_and_ignore_terminal_or_unknown_runs():
    registry, record = _registry()
    registry.start(conversation_id="conv-2", user_email=OWNER, run_id="run-2")
    seen = []
    registry.add_token_listener("run-2", lambda *a: seen.append(a[0]))
    registry.note_stream_token("run-1", "other", True, False)
    registry.note_stream_token("nope", "ghost", True, False)
    registry.note_stream_token("run-2", "mine", True, False)
    registry.set_status("run-2", RunStatus.COMPLETED)
    registry.note_stream_token("run-2", "late", False, False)
    assert seen == ["mine"]
    assert record.stream.text() == "other"


def test_listeners_are_dropped_when_the_run_is_removed():
    registry, _ = _registry()
    registry.add_token_listener("run-1", lambda *a: None)
    registry.remove("run-1")
    assert registry._token_listeners == {}


def test_no_listeners_means_unchanged_behaviour():
    registry, record = _registry()
    assert registry._token_listeners == {}
    registry.note_stream_token("run-1", "a", True, False)
    registry.note_stream_token("run-1", "b", False, False)
    assert record.stream.text() == "ab"
    assert registry._token_listeners == {}  # nothing allocated by the hot path
