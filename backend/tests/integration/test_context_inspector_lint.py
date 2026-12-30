from backend.models.context import ContextPage, ContextPageVersion
from backend.policy.auth import ActorContext
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.read.domain_read import DomainReadService

UNCLOSED_FENCE_BODY = "# Title\n\n```python\nx = 1\n"


def _editor(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        workspace_role="editor",
        role="editor",
        workspace_id=workspace_id,
    )


def test_required_fence_warning_survives_disabled_setting(
    session_factory, page_service
):
    page = page_service.write_page(
        workspace_slug="default",
        slug="bad-fence-off",
        title="Title bad-fence-off",
        body_md=UNCLOSED_FENCE_BODY,
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        # A legacy false setting cannot disable this required publishing check.
        workspace.lint_policy = {"md.code_fence_balance": False}
        detail = DomainReadService().context_page_inspector(
            session,
            workspace.id,
            session.get(ContextPage, page.id),
            session.get(ContextPageVersion, page.version_id),
            _editor(workspace.id),
            section="summary",
        )
        assert any("fence" in w.lower() for w in detail["warnings"])
