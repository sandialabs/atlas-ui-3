"""REST API for per-user working-context settings (issue #1306).

Stores the user's active workspace and selections (tools, prompts, data
sources, RAG toggle, active prompt, model, agent mode, theme preferences) so they
follow the user across browsers and devices. Reads are scoped to the
authenticated user; writes use optimistic concurrency (``expected_version``)
so two devices or replicas cannot silently overwrite each other.
"""

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, BeforeValidator, Field, StringConstraints, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from atlas.modules.chat_history.user_settings_repository import MAX_WORKSPACE_ID_LEN, SettingsVersionConflict
from atlas.modules.chat_history.workspace_repository import (
    MAX_SELECTION_ITEMS,
    MAX_SELECTION_KEY_LEN,
    StorageCommitUncertain,
)
from atlas.routes.storage_errors import commit_uncertain_error, get_storage_user, log_storage_failure

logger = logging.getLogger(__name__)

# Handlers are plain ``def``: the repositories block on the database, and
# FastAPI runs sync handlers in its threadpool, so a slow database cannot
# stall the event loop for every other request on this replica.
router = APIRouter(prefix="/api/user-settings", tags=["user-settings"])

STORAGE_UNAVAILABLE_DETAIL = (
    "Settings storage is unavailable; your change was not saved. "
    "Try again, or contact your administrator if this persists."
)
STORAGE_READ_UNAVAILABLE_DETAIL = (
    "Settings storage is unavailable; your saved settings could not be loaded. "
    "Try again, or contact your administrator if this persists."
)
COMMIT_UNCERTAIN_DETAIL = (
    "Settings storage did not confirm your change; it may have been saved. "
    "Reload your settings before trying again."
)
CONFLICT_MESSAGE = "Settings were changed elsewhere; reload them before saving."


# Bounds on what one account may store: the repository's own limits
# (references are short ids), enforced here so an oversized change is
# refused outright instead of being parsed whole and then trimmed. They keep
# an authenticated client from forcing large allocations or an oversized
# stored document.
# Above the largest valid body (three full selections of maximum-length
# references, about 460 KB of plain JSON), so a valid change is never refused.
MAX_REQUEST_BODY_BYTES = 1024 * 1024
BODY_TOO_LARGE_DETAIL = "The settings change is too large."

SettingString = Annotated[str, StringConstraints(max_length=MAX_SELECTION_KEY_LEN)]
WorkspaceId = Annotated[str, StringConstraints(max_length=MAX_WORKSPACE_ID_LEN)]
Selection = Annotated[list[SettingString], Field(max_length=MAX_SELECTION_ITEMS)]


def _theme_string(value: object) -> str | None:
    # Invalid values are ignored, not clears. The repository checks exact
    # enum membership; keep at most a short string to pass to it.
    return value if isinstance(value, str) and len(value) <= MAX_SELECTION_KEY_LEN else None


ThemeSetting = Annotated[SettingString | None, BeforeValidator(_theme_string)]


class UserSettingsChanges(BaseModel):
    """The closed set of settings a client may save; extra keys are rejected."""

    model_config = {"extra": "forbid"}

    active_workspace_id: Optional[WorkspaceId] = None
    selected_tools: Optional[Selection] = None
    selected_prompts: Optional[Selection] = None
    selected_data_sources: Optional[Selection] = None
    rag_enabled: Optional[bool] = None
    active_prompt_key: Optional[SettingString] = None
    selected_model: Optional[SettingString] = None
    compliance_level_filter: Optional[SettingString] = None
    agent_mode_enabled: Optional[bool] = None
    auto_approve_tools: Optional[bool] = None
    # The built-in memory switch (a security choice; see workingContext.js).
    use_memory: Optional[bool] = None
    # "none", "local" or "server"; any other value is ignored, not stored.
    save_mode: Optional[SettingString] = None
    theme: ThemeSetting = None
    theme_accent: ThemeSetting = None
    theme_density: ThemeSetting = None
    theme_width: ThemeSetting = None
    theme_font: ThemeSetting = None


class UpdateUserSettingsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    changes: UserSettingsChanges
    expected_version: int = Field(..., ge=0)


async def _update_body(request: Request) -> UpdateUserSettingsRequest:
    """The PATCH body, read with a size cap before it is parsed.

    A declared length over the cap is refused before reading; a body sent
    without one (chunked) is refused as soon as it passes the cap.
    """
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_REQUEST_BODY_BYTES:
        raise HTTPException(status_code=413, detail=BODY_TOO_LARGE_DETAIL)
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_REQUEST_BODY_BYTES:
            raise HTTPException(status_code=413, detail=BODY_TOO_LARGE_DETAIL)
        chunks.append(chunk)
    try:
        return UpdateUserSettingsRequest.model_validate_json(b"".join(chunks))
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_url=False, include_context=False)) from None


def _require_repo():
    from atlas.infrastructure.app_factory import app_factory

    settings = app_factory.get_config_manager().app_settings
    if not settings.user_settings_sync_effective:
        raise HTTPException(status_code=404, detail="Feature not enabled")
    repo = getattr(app_factory, "user_settings_repository", None)
    if repo is None:
        raise HTTPException(status_code=503, detail=app_factory.user_data_unavailable_reason())
    return repo


@router.get("")
def get_user_settings(current_user: str = Depends(get_storage_user)):
    """Return the user's saved settings; ``version`` 0 means nothing saved yet."""
    repo = _require_repo()
    try:
        return repo.get_settings(current_user)
    except SQLAlchemyError as exc:
        log_storage_failure(logger, "User settings read failed", exc)
        raise HTTPException(status_code=503, detail=STORAGE_READ_UNAVAILABLE_DETAIL) from None


@router.patch("")
def update_user_settings(
    current_user: str = Depends(get_storage_user),
    # Before the body is read: with the feature off (or storage down) the
    # answer is 404/503, never a 413 or 422 about a body nobody will store.
    repo=Depends(_require_repo),
    body: UpdateUserSettingsRequest = Depends(_update_body),
):
    """Merge the sent keys into the stored settings if ``expected_version`` is current."""
    try:
        return repo.update_settings(
            current_user,
            body.changes.model_dump(exclude_unset=True),
            body.expected_version,
        )
    except SettingsVersionConflict as conflict:
        raise HTTPException(
            status_code=409,
            detail={"message": CONFLICT_MESSAGE, "current": conflict.current_state},
        ) from None
    except StorageCommitUncertain as exc:
        log_storage_failure(logger, "User settings commit outcome unknown", exc)
        raise commit_uncertain_error(COMMIT_UNCERTAIN_DETAIL) from None
    except SQLAlchemyError as exc:
        log_storage_failure(logger, "User settings write failed", exc)
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE_DETAIL) from None
