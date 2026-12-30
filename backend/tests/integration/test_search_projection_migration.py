from datetime import UTC, datetime, timedelta
from importlib import import_module

from sqlalchemy import select

from backend.models.context import (
    ContextPage,
    ContextPageVersion,
    PageLink,
    PageNameIndex,
)
from backend.models.workspace import Workspace

migration = import_module("backend.migrations.versions.v0_1.efcbcf724889_core_schema")


def _page_with_versions(session):
    workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
    page = ContextPage(
        workspace_id=workspace.id,
        slug="legacy-page",
        title="Legacy Page",
        page_type="concept",
        aliases=["옛문서", "Legacy Alias"],
    )
    session.add(page)
    session.flush()

    def version(number, status):
        return ContextPageVersion(
            workspace_id=workspace.id,
            page_id=page.id,
            version_no=number,
            body_md=f"# Legacy Page\n\n{status}",
            content_hash=f"legacy-{number}",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="tester",
            version_status=status,
        )

    published = version(1, "published_snapshot")
    draft = version(2, "draft")
    session.add_all([published, draft])
    session.flush()
    page.current_published_version_id = page.current_version_id = published.id
    page.latest_draft_version_id = draft.id
    session.flush()
    return page, published, draft


def test_backfill_projects_existing_live_heads_without_writes(session_factory):
    with session_factory.begin() as session:
        page, published, draft = _page_with_versions(session)
        migration._backfill_page_name_index(session.connection())

        rows = session.execute(
            select(
                PageNameIndex.visibility_scope,
                PageNameIndex.name_norm,
                PageNameIndex.name_kind,
                PageNameIndex.source_version_id,
            ).where(PageNameIndex.page_id == page.id)
        ).all()

    assert set(rows) == {
        (scope, norm, kind, version_id)
        for scope, version_id in (("published", published.id), ("draft", draft.id))
        for norm, kind in (
            ("legacy-page", "slug"),
            ("legacy page", "title"),
            ("옛문서", "alias"),
            ("legacy alias", "alias"),
        )
    }


def test_downgrade_dedupes_version_scoped_page_links(session_factory):
    with session_factory.begin() as session:
        page, published, draft = _page_with_versions(session)
        # The published link must win even when the draft is newer.
        now = datetime.now(UTC)
        for version, created_at in ((published, now - timedelta(days=1)), (draft, now)):
            session.add(
                PageLink(
                    workspace_id=page.workspace_id,
                    source_page_id=page.id,
                    source_version_id=version.id,
                    target_slug="dedupe-target",
                    occurrence_count=1,
                    created_at=created_at,
                )
            )
        session.flush()
        migration._dedupe_page_links_for_downgrade(session.connection())

        assert session.scalars(
            select(PageLink.source_version_id).where(PageLink.source_page_id == page.id)
        ).all() == [published.id]
