"""Time injection on user messages, not the system prompt (issues #823, #1275).

The model is told what time it is through a ``<message_time>`` tag on each
user message, rendered from that message's stored timestamp. The system prompt
is never touched, so it -- and every earlier turn -- is byte-identical from one
turn to the next and prompt caching can reuse it.
"""
from datetime import datetime, timedelta, timezone

import pytest

from atlas.application.chat.preprocessors.message_builder import MessageBuilder
from atlas.domain.messages.message_time import (
    MessageTimeAnnotator,
    strip_message_time,
    strip_message_times,
)
from atlas.domain.messages.models import (
    CONTEXT_CHECKPOINT_KEY,
    CONTEXT_CHECKPOINT_MESSAGE_TYPE,
    Message,
    MessageRole,
)
from atlas.domain.sessions.models import Session
from atlas.domain.team_prompt import TeamPrompt, is_team_prompt_message
from atlas.domain.unified_rag_service import _extract_query_text
from atlas.modules.config import ConfigManager
from atlas.modules.prompts.prompt_provider import PromptProvider

T0 = datetime(2026, 8, 21, 14, 30, tzinfo=timezone.utc)


# --- MessageTimeAnnotator ---------------------------------------------------------


def test_tag_shows_send_time():
    tag = MessageTimeAnnotator("UTC", 5).tag(T0)
    assert tag == "<message_time>2026-08-21 14:30 UTC</message_time>"


def test_timezone_is_respected():
    # America/Denver in August is MDT = UTC-6.
    tag = MessageTimeAnnotator("America/Denver", 0).tag(T0.replace(hour=20))
    assert "2026-08-21 14:30 MDT" in tag


def test_unknown_timezone_falls_back_to_utc():
    assert "14:30 UTC" in MessageTimeAnnotator("Mars/Olympus", 0).tag(T0)


def test_no_elapsed_note_without_previous_message():
    assert "previous" not in MessageTimeAnnotator("UTC", 5).tag(T0, None)


def test_no_elapsed_note_below_threshold():
    tag = MessageTimeAnnotator("UTC", 5).tag(T0, T0 - timedelta(seconds=30))
    assert "previous" not in tag


def test_elapsed_note_at_threshold():
    tag = MessageTimeAnnotator("UTC", 5).tag(T0, T0 - timedelta(minutes=10))
    assert "about 10 minutes after the previous user message" in tag


def test_refresh_zero_disables_note_but_keeps_time():
    tag = MessageTimeAnnotator("UTC", 0).tag(T0, T0 - timedelta(hours=3))
    assert "previous" not in tag
    assert "2026-08-21 14:30" in tag


def test_naive_timestamps_treated_as_utc():
    tag = MessageTimeAnnotator("UTC", 5).tag(T0, datetime(2026, 8, 21, 13, 0))
    assert "about 90 minutes" in tag


def test_annotate_prefixes_content():
    out = MessageTimeAnnotator("UTC", 5).annotate("Hello", T0)
    assert out == "<message_time>2026-08-21 14:30 UTC</message_time>\n\nHello"


# --- Stripping ---------------------------------------------------------------------


def test_strip_round_trips():
    annotator = MessageTimeAnnotator("UTC", 5)
    text = "What is the status?\nSecond line."
    assert strip_message_time(annotator.annotate(text, T0, T0 - timedelta(hours=1))) == text


def test_strip_leaves_text_without_tag_alone():
    assert strip_message_time("no tag <b>here</b>") == "no tag <b>here</b>"
    assert strip_message_time(None) is None


def test_strip_message_times_handles_blocks_and_does_not_mutate():
    tagged = MessageTimeAnnotator("UTC", 5).annotate("Hi", T0)
    messages = [
        {"role": "system", "content": tagged},  # only user content is touched
        {"role": "user", "content": tagged},
        {"role": "user", "content": [
            {"type": "file", "file": {"file_data": "x"}},
            {"type": "text", "text": tagged},
        ]},
    ]
    out = strip_message_times(messages)
    assert out[0]["content"] == tagged
    assert out[1]["content"] == "Hi"
    assert out[2]["content"][1]["text"] == "Hi"
    assert out[2]["content"][0] == messages[2]["content"][0]
    # Inputs untouched.
    assert messages[1]["content"] == tagged
    assert messages[2]["content"][1]["text"] == tagged


def test_rag_query_extraction_drops_tag():
    tagged = MessageTimeAnnotator("UTC", 5).annotate("vacation policy", T0)
    assert _extract_query_text([{"role": "user", "content": tagged}]) == "vacation policy"


# --- MessageBuilder ----------------------------------------------------------------


def _config(tmp_path, **settings):
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir(exist_ok=True)
    (prompts_dir / "system_prompt.md").write_text("Assistant for {user_email}.")
    config_manager = ConfigManager()
    config_manager.app_settings.prompt_base_path = str(prompts_dir)
    config_manager.app_settings.system_prompt_filename = "system_prompt.md"
    config_manager.app_settings.system_prompt_timezone = "UTC"
    config_manager.app_settings.system_prompt_time_refresh_minutes = 5
    for key, value in settings.items():
        setattr(config_manager.app_settings, key, value)
    return config_manager


def _builder(config_manager):
    return MessageBuilder(prompt_provider=PromptProvider(config_manager), config_manager=config_manager)


async def _two_turns(builder, custom=None, gap=timedelta(minutes=30)):
    """Build turn 1, then add a reply and a later user message and build turn 2."""
    session = Session(user_email="test@example.com")
    session.history.add_message(Message(role=MessageRole.USER, content="First question", timestamp=T0))
    turn1 = await builder.build_messages(session=session, include_files_manifest=False, custom_system_prompt=custom)
    session.history.add_message(Message(role=MessageRole.ASSISTANT, content="First answer", timestamp=T0))
    session.history.add_message(Message(role=MessageRole.USER, content="Second question", timestamp=T0 + gap))
    turn2 = await builder.build_messages(session=session, include_files_manifest=False, custom_system_prompt=custom)
    return session, turn1, turn2


@pytest.mark.asyncio
@pytest.mark.parametrize("custom", [None, "You only speak in haiku.", TeamPrompt(text="Team rules.")])
async def test_request_prefix_is_identical_across_turns(tmp_path, custom):
    """System prompt (default, custom or team) and the whole first turn are
    byte-identical in the second turn's request, so a prefix cache matches."""
    _, turn1, turn2 = await _two_turns(_builder(_config(tmp_path)), custom=custom)
    assert turn2[: len(turn1)] == turn1
    system = turn1[0]["content"]
    assert "message_time" not in system
    assert "Current Date" not in system


@pytest.mark.asyncio
async def test_latest_user_message_carries_time_and_elapsed_note(tmp_path):
    session, turn1, turn2 = await _two_turns(_builder(_config(tmp_path)))
    assert turn1[-1]["content"] == "<message_time>2026-08-21 14:30 UTC</message_time>\n\nFirst question"
    assert turn2[-1]["content"] == (
        "<message_time>2026-08-21 15:00 UTC; about 30 minutes after the previous user message"
        "</message_time>\n\nSecond question"
    )
    # Assistant turns are never tagged.
    assert turn2[-2]["content"] == "First answer"
    # Stored history is not modified.
    assert [m.content for m in session.history.messages] == ["First question", "First answer", "Second question"]


@pytest.mark.asyncio
async def test_default_and_custom_prompts_are_sent_unchanged(tmp_path):
    builder = _builder(_config(tmp_path))
    _, turn1, _ = await _two_turns(builder)
    assert turn1[0] == {"role": "system", "content": "Assistant for test@example.com."}
    _, custom1, _ = await _two_turns(builder, custom="You only speak in haiku.")
    assert custom1[0] == {"role": "system", "content": "You only speak in haiku."}


@pytest.mark.asyncio
async def test_team_prompt_block_is_not_tagged(tmp_path):
    _, turn1, _ = await _two_turns(_builder(_config(tmp_path)), custom=TeamPrompt(text="Team rules."))
    team = [m for m in turn1 if is_team_prompt_message(m)]
    assert len(team) == 1
    assert "message_time" not in team[0]["content"]
    assert turn1[-1]["content"].startswith("<message_time>")


@pytest.mark.asyncio
async def test_disabled_sends_no_time_at_all(tmp_path):
    _, turn1, turn2 = await _two_turns(_builder(_config(tmp_path, time_injection_enabled=False)))
    assert all("message_time" not in str(m["content"]) for m in turn1 + turn2)
    assert turn2[-1]["content"] == "Second question"


@pytest.mark.asyncio
async def test_refresh_zero_keeps_time_without_note(tmp_path):
    _, _, turn2 = await _two_turns(_builder(_config(tmp_path, system_prompt_time_refresh_minutes=0)))
    assert turn2[-1]["content"].startswith("<message_time>2026-08-21 15:00 UTC</message_time>")


@pytest.mark.asyncio
async def test_without_config_no_system_prompt_and_no_time():
    session = Session(user_email="test@example.com")
    session.history.add_message(Message(role=MessageRole.USER, content="Hello"))
    messages = await MessageBuilder().build_messages(session=session, include_files_manifest=False)
    assert messages == [{"role": "user", "content": "Hello"}]


@pytest.mark.asyncio
async def test_multimodal_message_keeps_tag_in_text_block(tmp_path):
    builder = _builder(_config(tmp_path))
    session = Session(user_email="test@example.com")
    session.context["files"] = {
        "photo.png": {"image_b64": "aW1n", "image_mime_type": "image/png"},
        "doc.pdf": {"pdf_b64": "cGRm", "pdf_mime_type": "application/pdf"},
    }
    session.history.add_message(Message(role=MessageRole.USER, content="Describe these", timestamp=T0))
    messages = await builder.build_messages(
        session=session, include_files_manifest=False, model_supports_vision=True, model_supports_pdf=True,
    )
    blocks = messages[-1]["content"]
    assert [b["type"] for b in blocks] == ["file", "text", "image_url"]
    assert blocks[1]["text"] == "<message_time>2026-08-21 14:30 UTC</message_time>\n\nDescribe these"
    assert strip_message_times(messages)[-1]["content"][1]["text"] == "Describe these"


def test_elapsed_note_survives_compaction_of_previous_message():
    """The gap is measured over the full history, compacted rows included, so a
    message renders the same after a checkpoint covers the one before it."""
    annotator = MessageTimeAnnotator("UTC", 5)
    session = Session(user_email="test@example.com")
    old = Message(role=MessageRole.USER, content="old", timestamp=T0)
    reply = Message(role=MessageRole.ASSISTANT, content="reply", timestamp=T0)
    session.history.add_message(old)
    session.history.add_message(reply)
    session.history.add_message(
        Message(role=MessageRole.USER, content="new", timestamp=T0 + timedelta(minutes=20))
    )
    before = session.history.get_messages_for_llm(time_annotator=annotator)
    tagged_new = before[-1]["content"]
    assert "about 20 minutes" in tagged_new

    session.history.add_message(Message(
        role=MessageRole.SYSTEM,
        content="",
        metadata={
            "message_type": CONTEXT_CHECKPOINT_MESSAGE_TYPE,
            CONTEXT_CHECKPOINT_KEY: {"summary": "Earlier chat.", "through_message_id": str(reply.id)},
        },
    ))
    after = session.history.get_messages_for_llm(time_annotator=annotator)
    assert all("old" != m["content"] for m in after)
    # The surviving message keeps its tag (the checkpoint block is folded in front).
    assert after[0]["content"].endswith(tagged_new)
    # Without an annotator the output is exactly what it was before #1275.
    assert session.history.get_messages_for_llm()[0]["content"].endswith("\n\nnew")


def test_prompt_provider_output_is_unchanged(tmp_path):
    provider = PromptProvider(_config(tmp_path))
    assert provider.get_system_prompt(user_email="a@b.c") == "Assistant for a@b.c."
