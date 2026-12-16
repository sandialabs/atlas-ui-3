"""REST API for per-user working-context settings (issue #1306).

Stores the user's active workspace and selections (tools, prompts, data
sources, RAG toggle, active prompt, model, agent mode) server-side so they
follow the user across browsers and devices. Reads are scoped to the
authenticated user; writes use optimistic concurrency (``expected_version``)
so two devices or replicas cannot silently overwrite each other.
"""

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from atlas.core.log_sanitizer import get_current_user
from atlas.modules.chat_history.user_settings_repository import SettingsVersionConflict
from atlas.modules.chat_history.workspace_repository import StorageCommitUncertain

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
COMMIT_UNCERTAIN_HEADER = "X-Atlas-Commit-Uncertain"
CONFLICT_MESSAGE = "Settings were changed elsewhere; reload them before saving."


class UserSettingsChanges(BaseModel):
    """The closed set of settings a client may save; extra keys are rejected."""

    model_config = {"extra": "forbid"}

    active_workspace_id: Optional[str] = None
    selected_tools: Optional[list[str]] = None
    selected_prompts: Optional[list[str]] = None
    selected_data_sources: Optional[list[str]] = None
    rag_enabled: Optional[bool] = None
    active_prompt_key: Optional[str] = None
    selected_model: Optional[str] = None
    compliance_level_filter: Optional[str] = None
    agent_mode_enabled: Optional[bool] = None
    auto_approve_tools: Optional[bool] = None
    # "none", "local" or "server"; any other value is ignored, not stored.
    save_mode: Optional[str] = None


class UpdateUserSettingsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    changes: UserSettingsChanges
    expected_version: int = Field(..., ge=0)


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
def get_user_settings(current_user: str = Depends(get_current_user)):
    """Return the user's saved settings; ``version`` 0 means nothing saved yet."""
    repo = _require_repo()
    try:
        return repo.get_settings(current_user)
    except SQLAlchemyError:
        logger.exception("User settings read failed")
        raise HTTPException(status_code=503, detail=STORAGE_READ_UNAVAILABLE_DETAIL) from None


@router.patch("")
def update_user_settings(
    body: UpdateUserSettingsRequest,
    current_user: str = Depends(get_current_user),
):
    """Merge the sent keys into the stored settings if ``expected_version`` is current."""
    repo = _require_repo()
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
    except StorageCommitUncertain:
        logger.exception("User settings commit outcome unknown")
        raise HTTPException(
            status_code=503,
            detail=COMMIT_UNCERTAIN_DETAIL,
            headers={COMMIT_UNCERTAIN_HEADER: "true"},
        ) from None
    except SQLAlchemyError:
        logger.exception("User settings write failed")
        raise HTTPException(status_code=503, detail=STORAGE_UNAVAILABLE_DETAIL) from None
