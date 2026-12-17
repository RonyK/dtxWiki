from backend.mcp.scopes import (
    expanded_actor_scopes,
    visible_tool_names,
)
from backend.policy.auth import ActorContext


def test_mcp_read_umbrella_excludes_privileged_scopes():
    # Codex #4/#7: read-only must NOT grant audit-read or review-read.
    scopes = expanded_actor_scopes(actor_with_scopes(("mcp:read",)))
    assert "audit-read" not in scopes
    assert "review-read" not in scopes
    assert "maintenance-write" not in scopes
    assert {"read", "search", "context-read", "workspace-read"}.issubset(scopes)


def test_mcp_audit_scope_exposes_change_history():
    names = set(visible_tool_names(actor_with_scopes(("audit-read",))))

    assert "list_changes" in names


def test_offline_access_token_has_exactly_the_same_capabilities_as_without_it():
    without_offline_access = actor_with_scopes(("mcp:read",))
    with_offline_access = actor_with_scopes(("mcp:read", "offline_access"))

    assert expanded_actor_scopes(with_offline_access) == expanded_actor_scopes(
        without_offline_access
    )
    assert "offline_access" not in expanded_actor_scopes(with_offline_access)
    assert visible_tool_names(with_offline_access) == visible_tool_names(
        without_offline_access
    )


def actor_with_scopes(scopes: tuple[str, ...]) -> ActorContext:
    return ActorContext(
        actor_kind="human",
        actor_id="test-user",
        scopes=scopes,
        workspace_role="owner",
    )
