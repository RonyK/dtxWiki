from uuid import uuid4

import pytest

from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.services.read.domain_read import DomainReadService
from backend.services.read_errors import ReadNotFoundError


def _owner(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="domain-read-scope-owner",
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def test_context_read_and_fetch_treat_foreign_ids_as_missing(page_service):
    service = DomainReadService()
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
        missing_id = uuid4()
        actor = _owner(workspace.id)

        def read(page_id):
            with pytest.raises(ReadNotFoundError) as error:
                service.read_context_page(session, workspace.id, page_id, actor=actor)
            return error.value

        def fetch(page_id):
            with pytest.raises(ReadNotFoundError) as error:
                service.fetch_target(
                    session, workspace.id, page_id, "context_page", actor=actor
                )
            return error.value

        assert str(read(foreign_page.id)) == str(read(missing_id))
        assert str(fetch(foreign_page.id)) == str(fetch(missing_id))
