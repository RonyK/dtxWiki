from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.models.context import ContextPage
from backend.models.workspace import Workspace
from backend.repositories import context_page_repo
from backend.schemas.context_write import PublishContextPageRequest, WriteDraftRequest
from backend.services.context import write_service as context_write_service
from backend.services.context.page_service import PageService
from backend.services.context.write_service import ContextWriteService


class _ReachedPageLock(Exception):
    pass


@pytest.fixture
def lock_guard(session_factory):
    with session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        page = ContextPage(
            workspace_id=workspace_id,
            slug="lock-order-page",
            title="Lock order page",
            page_type="overview",
            tags=[],
            aliases=[],
            lifecycle_status="draft",
        )
        session.add(page)
        session.flush()

    class Guard:
        locked = False

        def lock_workspace_for_usage(self, workspace_id):
            assert workspace_id == page.workspace_id
            self.locked = True

        def stop_at_page_lock(self, *_args, **_kwargs):
            assert self.locked
            raise _ReachedPageLock

    return page, Guard()


@pytest.mark.parametrize(
    "operation",
    ["publish_draft", "restore_version", "write_page", "update_page", "autosave_page"],
)
def test_page_service_locks_media_before_context_page(
    operation, monkeypatch, session_factory, lock_guard
):
    page, guard = lock_guard
    page_lock = (
        "get_page_by_slug_for_update"
        if operation == "write_page"
        else "get_page_by_id_for_update"
    )
    monkeypatch.setattr(context_page_repo, page_lock, guard.stop_at_page_lock)
    service = PageService(
        session_factory, context_media_repository_factory=lambda _: guard
    )
    actor = dict(
        actor_kind="human", actor_id=str(uuid4()), actor_provenance="browser_session"
    )
    with pytest.raises(_ReachedPageLock):
        if operation == "publish_draft":
            service.publish_draft(
                page_id=page.id,
                version_id=uuid4(),
                reason="publish",
                publish_despite_findings=False,
                **actor,
            )
        elif operation == "restore_version":
            service.restore_version(page_id=page.id, version_id=uuid4(), **actor)
        elif operation == "write_page":
            service.write_page(
                workspace_slug="default",
                slug="new-lock-order-page",
                title="New",
                body_md="# New",
                **actor,
            )
        else:
            edit = dict(
                page_id=page.id,
                title="Updated",
                body_md="# Updated",
                base_version_id=uuid4(),
                base_content_hash="0" * 64,
                **actor,
            )
            if operation == "update_page":
                service.update_page(**edit)
            else:
                service.autosave_page(
                    workspace_id=page.workspace_id,
                    idempotency_key="lock-order-autosave",
                    **edit,
                )


@pytest.mark.parametrize("operation", ["write_draft", "publish_draft"])
def test_context_write_service_locks_media_before_context_page(
    operation, monkeypatch, session_factory, lock_guard
):
    page, guard = lock_guard
    service = ContextWriteService(context_media_repository_factory=lambda _: guard)
    with session_factory.begin() as session, pytest.raises(_ReachedPageLock):
        if operation == "write_draft":
            monkeypatch.setattr(
                ContextWriteService, "_get_or_create_page", guard.stop_at_page_lock
            )
            service.write_draft(
                session=session,
                workspace_id=page.workspace_id,
                request=WriteDraftRequest(
                    title="Lock order draft",
                    page_type="overview",
                    body_markdown="# Lock order draft",
                    reason="test lock order",
                ),
                actor_kind="mcp_client",
                actor_id=str(uuid4()),
                actor_role="editor",
            )
        else:
            monkeypatch.setattr(
                context_write_service,
                "get_page_by_id_for_update",
                guard.stop_at_page_lock,
            )
            service.publish_draft(
                session=session,
                workspace_id=page.workspace_id,
                page_id=page.id,
                request=PublishContextPageRequest(
                    version_id=uuid4(), reason="test lock order"
                ),
                actor_kind="human",
                actor_id=str(uuid4()),
            )
