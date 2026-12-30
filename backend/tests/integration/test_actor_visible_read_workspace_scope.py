from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.services.read.actor_visible_read import (
    context_page_id_visible,
    resolve_visible_context_version,
)


def _owner(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="actor-visible-owner",
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def test_context_id_and_version_resolution_treat_foreign_ids_as_missing(
    page_service,
):
    foreign_page = page_service.write_page(
        workspace_slug="default",
        slug="foreign-page",
        title="Foreign page",
        body_md="# Foreign body",
        actor_kind="human",
        actor_id="foreign-author",
        actor_provenance="browser_session",
    )
    with page_service.session_factory.begin() as session:
        workspace = Workspace(slug="local", title="Local", name="Local")
        session.add(workspace)
        session.flush()
        actor = _owner(workspace.id)

        assert not context_page_id_visible(
            session, foreign_page.id, actor, workspace_id=workspace.id
        )
        foreign_version_result = resolve_visible_context_version(
            session,
            workspace_id=workspace.id,
            page_id=None,
            version_id=foreign_page.version_id,
            actor=actor,
        )
        foreign_page_result = resolve_visible_context_version(
            session,
            workspace_id=workspace.id,
            page_id=foreign_page.id,
            version_id=None,
            actor=actor,
        )

    assert foreign_version_result == (None, None)
    assert foreign_page_result == (None, None)
