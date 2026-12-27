"""All 17 SQLAlchemy 2.0 ORM models for Googly (ARCHITECTURE.md §3)."""

from app.database import Base
from app.models._helpers import (
    dump_json,
    ensure_utc,
    iso_utc,
    load_json_dict,
    load_json_list,
    new_uuid,
    utcnow,
)
from app.models.auth import (
    COMMUNITY_ROLES,
    ROLE_AVATAR_COLORS,
    Invite,
    User,
    WorkspaceSettings,
)
from app.models.chat import Chat, ChatArtifact, ChatAsset, ChatCollaborator, Message
from app.models.integrations import (
    DEFAULT_MCP_SCOPES_JSON,
    McpServer,
    McpToken,
    OAuthAuthCode,
    OAuthClient,
    OAuthToken,
    SocialDesign,
)
from app.models.knowledge import KbChunk, KbDocument, KbRevision, Memory, Reference, Skill
from app.models.spaces import EventSpace

__all__ = [
    "Base",
    "new_uuid",
    "utcnow",
    "ensure_utc",
    "iso_utc",
    "load_json_list",
    "load_json_dict",
    "dump_json",
    "COMMUNITY_ROLES",
    "ROLE_AVATAR_COLORS",
    "DEFAULT_MCP_SCOPES_JSON",
    # All 21 Tables:
    "User",
    "Invite",
    "WorkspaceSettings",
    "EventSpace",
    "KbDocument",
    "KbRevision",
    "KbChunk",
    "Skill",
    "Reference",
    "Memory",
    "Chat",
    "ChatCollaborator",
    "Message",
    "ChatAsset",
    "ChatArtifact",
    "McpServer",
    "McpToken",
    "SocialDesign",
    "OAuthClient",
    "OAuthAuthCode",
    "OAuthToken",
]
