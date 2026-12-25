"""Message builder - constructs messages with history and files manifest."""

import logging
from typing import Any, Dict, List, Optional

from atlas.domain.messages.message_time import MessageTimeAnnotator
from atlas.domain.sessions.models import Session
from atlas.domain.team_prompt import TeamPrompt, is_team_prompt_message, with_precedence_notice
from atlas.modules.prompts.prompt_provider import PromptProvider

from ..utilities import file_processor

logger = logging.getLogger(__name__)


def build_session_context(session: Session) -> Dict[str, Any]:
    """
    Build session context dictionary from session.

    Args:
        session: Chat session

    Returns:
        Session context dictionary
    """
    return {
        "session_id": session.id,
        "user_email": session.user_email,
        "files": session.context.get("files", {}),
        **session.context
    }


def _build_multimodal_user_message(
    content: str,
    image_files: List[Dict[str, Any]],
    pdf_files: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Build a multimodal user message with inline image and/or PDF content blocks.

    Images use the OpenAI ``image_url`` (data URI) format; PDFs use the
    OpenAI-spec ``file`` block with ``file_data``. LiteLLM translates both to
    the correct provider-specific format (for Bedrock, a Converse document
    block for PDFs).

    Block order is documents, then text, then images. Placing PDFs before the
    text follows Anthropic's guidance to put documents first; keeping text
    before images preserves the original vision message layout.

    Args:
        content: Text content of the message
        image_files: Dicts with keys "image_b64" and "image_mime_type"
        pdf_files: Dicts with keys "pdf_b64" and "pdf_mime_type"

    Returns:
        Message dict with a content list of document, text, and image blocks
    """
    content_blocks: List[Dict[str, Any]] = []
    for pdf in pdf_files:
        b64 = pdf.get("pdf_b64", "")
        mime = pdf.get("pdf_mime_type", "application/pdf")
        content_blocks.append({
            "type": "file",
            "file": {
                "file_data": f"data:{mime};base64,{b64}",
                "format": mime,
            },
        })
    content_blocks.append({"type": "text", "text": content})
    for img in image_files:
        b64 = img.get("image_b64", "")
        mime = img.get("image_mime_type", "image/png")
        content_blocks.append({
            "type": "image_url",
            "image_url": {
                "url": f"data:{mime};base64,{b64}",
            },
        })
    return {"role": "user", "content": content_blocks}


class MessageBuilder:
    """
    Service that builds complete message arrays for LLM calls.

    Combines conversation history with files manifest and system prompt.
    """

    def __init__(self, prompt_provider: Optional[PromptProvider] = None, config_manager: Optional[Any] = None):
        """
        Initialize message builder.

        Args:
            prompt_provider: Optional prompt provider for loading system prompt
            config_manager: Optional config manager; used to read the
                TIME_INJECTION_ENABLED / SYSTEM_PROMPT_TIMEZONE /
                SYSTEM_PROMPT_TIME_REFRESH_MINUTES settings that tag each user
                message with the time it was sent (issues #823, #1275). When
                absent the provider's config_manager is used as a fallback; if
                neither is available no time is injected.
        """
        self.prompt_provider = prompt_provider
        self._config_manager = config_manager

    def time_annotator(self) -> Optional[MessageTimeAnnotator]:
        """The user-message time tagger, or None when time injection is off.

        Public so the agent loop can tag a steering message with the same
        bytes later turns render for it (issue #1275).
        """
        cm = self._config_manager
        if cm is None and self.prompt_provider is not None:
            cm = getattr(self.prompt_provider, "config_manager", None)
        settings = getattr(cm, "app_settings", None) if cm is not None else None
        if settings is None or getattr(settings, "time_injection_enabled", True) is False:
            return None
        timezone_name = getattr(settings, "system_prompt_timezone", "UTC") or "UTC"
        try:
            refresh = int(getattr(settings, "system_prompt_time_refresh_minutes", 5))
        except (TypeError, ValueError):
            refresh = 5
        return MessageTimeAnnotator(timezone_name, refresh)

    async def build_messages(
        self,
        session: Session,
        include_files_manifest: bool = True,
        include_system_prompt: bool = True,
        model_supports_vision: bool = False,
        model_supports_pdf: bool = False,
        custom_system_prompt: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Build messages array from session history and context.

        When *model_supports_vision* is True, any image files stored in the
        session context (via ``handle_session_files``) are attached as inline
        image content blocks on the last user message instead of being listed
        in the plain-text files manifest.

        Args:
            session: Current chat session
            include_files_manifest: Whether to append files manifest for non-image files
            include_system_prompt: Whether to prepend system prompt
            model_supports_vision: Whether the selected model supports vision input

        Returns:
            List of messages ready for LLM call
        """
        messages = []

        # Optionally add system prompt at the beginning. A user-supplied custom
        # prompt (issue #153) fully replaces the default system prompt. A team
        # prompt (issue #1169) never does: the platform prompt stays the system
        # message (plus a precedence notice) and the team text follows as a
        # delimited user-role message -- see atlas.domain.team_prompt.
        team_message = None
        if include_system_prompt:
            system_prompt = None
            if isinstance(custom_system_prompt, TeamPrompt):
                platform = (
                    self.prompt_provider.get_system_prompt(user_email=session.user_email)
                    if self.prompt_provider else None
                )
                system_prompt = with_precedence_notice(platform)
                team_message = custom_system_prompt.message()
                logger.debug("Using a team prompt below the platform system prompt")
            elif custom_system_prompt is not None and not isinstance(custom_system_prompt, str):
                raise TypeError("custom_system_prompt must be a str or a TeamPrompt")
            elif custom_system_prompt and custom_system_prompt.strip():
                system_prompt = custom_system_prompt
                logger.debug(
                    f"Using custom system prompt (len={len(system_prompt)})"
                )
            elif self.prompt_provider:
                system_prompt = self.prompt_provider.get_system_prompt(
                    user_email=session.user_email
                )
            if session.context.get("memory_enabled") is True:
                # Built-in memory is on for this turn: tell the model to use
                # it. Fixed text (it changes only when the user flips the
                # switch), so the system prompt stays cacheable.
                from atlas.application.chat.utilities.memory_turn import memory_nudge

                offered = session.context.get("memory_tools")
                nudge = memory_nudge(
                    getattr(self._config_manager, "app_settings", None),
                    offered if isinstance(offered, list) else None,
                )
                system_prompt = f"{system_prompt}\n\n{nudge}" if system_prompt else nudge
            if system_prompt:
                # The system prompt is sent exactly as selected: no timestamp
                # or other per-turn text goes in here, so it stays
                # byte-identical across turns and prefix caching can reuse it
                # (issue #1275). The time rides on the user messages below.
                messages.append({"role": "system", "content": system_prompt})
                logger.debug(f"Added system prompt (len={len(system_prompt)})")
            if team_message is not None:
                messages.append(team_message)

        # Get conversation history from session. Each user message is tagged
        # with the time it was sent (issues #823, #1275); the latest one is
        # this turn, so the model knows "now". Tags come from the stored
        # timestamps, never the clock, so earlier turns render the same bytes
        # every time and stay cacheable; the stored history is not modified.
        history_messages = session.history.get_messages_for_llm(
            time_annotator=self.time_annotator()
        )
        messages.extend(history_messages)

        # Build session context once for both vision and manifest handling.
        session_context = build_session_context(session)

        # When the model supports vision and/or PDF input, find the relevant
        # files in the session context and attach them as inline content blocks
        # on the last user message.
        if model_supports_vision or model_supports_pdf:
            files_ctx = session_context.get("files", {})
            image_files = [
                info for info in files_ctx.values()
                if info.get("image_b64") and info.get("image_mime_type")
            ] if model_supports_vision else []
            pdf_files = [
                info for info in files_ctx.values()
                if info.get("pdf_b64") and info.get("pdf_mime_type")
            ] if model_supports_pdf else []
            if image_files or pdf_files:
                # Replace the last user message with a multimodal version
                last_user_idx = None
                for i in range(len(messages) - 1, -1, -1):
                    # Never the team-prompt block (issue #1169): files belong
                    # to the user's own message, and rebuilding the block
                    # would drop its marker.
                    if messages[i].get("role") == "user" and not is_team_prompt_message(messages[i]):
                        last_user_idx = i
                        break
                if last_user_idx is not None:
                    original = messages[last_user_idx]
                    text_content = original.get("content") or ""
                    # Only convert if the content is still a plain string
                    if isinstance(text_content, str):
                        messages[last_user_idx] = _build_multimodal_user_message(
                            text_content, image_files, pdf_files
                        )
                        logger.info(
                            "Attached %d image(s) and %d PDF(s) to user message for model",
                            len(image_files), len(pdf_files),
                        )

        # Optionally add files manifest (non-image files, or all files when not vision)
        if include_files_manifest:
            files_in_context = session_context.get("files", {})
            logger.debug(f"Session has {len(files_in_context)} files: {list(files_in_context.keys())}")
            files_manifest = file_processor.build_files_manifest(
                session_context,
                exclude_vision_images=model_supports_vision,
                exclude_pdf_documents=model_supports_pdf,
            )
            if files_manifest:
                logger.debug(f"Adding files manifest to messages: {files_manifest['content'][:100]}")
                messages.append(files_manifest)

        return messages
