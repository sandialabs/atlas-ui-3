"""Chat history persistence module using SQLAlchemy with DuckDB/PostgreSQL."""

from .conversation_repository import ConversationRepository
from .database import PoolSettings, get_engine, get_session_factory, init_database

# Importing the memory models registers their tables on Base.metadata, so
# init_database's create_all sees them (the package always loads first).
from .memory_models import (
    MemoryRecord,
    MemoryRevisionRecord,
    MemoryTopicMemberRecord,
    MemoryTopicRecord,
)
from .models import (
    Base,
    ConversationRecord,
    MessageRecord,
    PromptLibraryAuditRecord,
    PromptLibraryGrantRecord,
    PromptLibraryPromptRecord,
    PromptLibraryVersionRecord,
    TagRecord,
    UserPromptRecord,
    UserSettingsRecord,
    UserWorkspaceRecord,
)
from .prompt_library_repository import PromptLibraryRepository
from .user_prompt_repository import UserPromptRepository
from .user_settings_repository import SettingsVersionConflict, UserSettingsRepository
from .workspace_repository import WorkspaceRepository

__all__ = [
    "PoolSettings",
    "get_engine",
    "get_session_factory",
    "init_database",
    "ConversationRepository",
    "PromptLibraryRepository",
    "UserPromptRepository",
    "UserSettingsRepository",
    "SettingsVersionConflict",
    "WorkspaceRepository",
    "Base",
    "ConversationRecord",
    "MessageRecord",
    "PromptLibraryAuditRecord",
    "PromptLibraryGrantRecord",
    "PromptLibraryPromptRecord",
    "PromptLibraryVersionRecord",
    "TagRecord",
    "UserPromptRecord",
    "UserSettingsRecord",
    "UserWorkspaceRecord",
    "MemoryRecord",
    "MemoryRevisionRecord",
    "MemoryTopicMemberRecord",
    "MemoryTopicRecord",
]
