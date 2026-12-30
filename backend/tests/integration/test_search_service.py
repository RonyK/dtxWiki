from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from backend.models.agent import AgentPage, AgentPageVersion
from backend.models.base import Base, utc_now
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextClaim,
    ContextPage,
    ContextPageVersion,
    PageNameIndex,
)
from backend.models.feedback import FeedbackItem
from backend.models.review import ReviewItem
from backend.models.tree import WorkspaceTreeNode
from backend.policy.auth import ActorContext
from backend.schemas.read import RankedResult
from backend.schemas.tree import TreeNodeUpdate
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context.page_service import PageService, sync_page_projections
from backend.services.indexing.fts5 import sync_agent_page_doc_sources
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.services.search.result_metadata import enrich_search_result_metadata
from backend.services.search.service import SearchService
from backend.services.workspace.tree_service import TreeService
from backend.tests.utils.context_git import (
    configure_test_context_storage,
    save_then_publish,
)
from backend.utils.content_hash import content_hash as calculate_content_hash


def make_session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return configure_test_context_storage(
        sessionmaker(bind=engine, expire_on_commit=False)
    )


def audit_actor(workspace_id, *, scopes=("audit-read",)) -> ActorContext:
    return ActorContext(
        actor_kind="mcp_client",
        actor_id="search-audit-test",
        scopes=scopes,
        workspace_id=workspace_id,
        workspace_role="viewer",
        role="viewer",
        token_kind="mcp_client",
    )


def add_agent_page(
    session,
    *,
    workspace_id,
    title: str,
    slug: str,
    body: str,
    category: str = "agent_guide",
    active: bool = False,
) -> AgentPage:
    page = AgentPage(
        workspace_id=workspace_id,
        category=category,
        title=title,
        slug=slug,
        lifecycle_status="active" if active else "draft",
    )
    session.add(page)
    session.flush()
    version = AgentPageVersion(
        workspace_id=page.workspace_id,
        agent_page_id=page.id,
        version_no=1,
        body_markdown=body,
        actor_type="human",
        version_status="active_snapshot" if active else "draft",
    )
    session.add(version)
    session.flush()
    if active:
        page.current_active_version_id = version.id
    else:
        page.latest_draft_version_id = version.id
    sync_agent_page_doc_sources(session, page)
    return page


def _user(workspace_id, role):
    return ActorContext(
        actor_kind="human",
        actor_id=role,
        workspace_id=workspace_id,
        workspace_role=role,
        role=role,
    )


def _viewer_session(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id="viewer-user",
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="viewer",
        role="viewer",
    )


def _owner(workspace_id):
    return ActorContext(
        actor_kind="system",
        actor_id="owner-test",
        scopes=("*",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def _draft(page, number, body, **metadata):
    return ContextPageVersion(
        workspace_id=page.workspace_id,
        page_id=page.id,
        parent_version_id=page.current_published_version_id,
        version_no=number,
        body_md=body,
        content_hash=calculate_content_hash(body),
        actor_type="human",
        created_by_actor_kind="human",
        created_by_actor_id="editor",
        version_status="draft",
        page_metadata=metadata,
    )


def _claim(version, body):
    return ContextClaim(
        workspace_id=version.workspace_id,
        page_version_id=version.id,
        claim_text=body,
        location_in_page={"kind": "whole_page"},
        claim_type="summary",
        created_by_actor_type="human",
    )


def _change(
    session,
    target,
    reason,
    *,
    trigger="context_page_publish",
    operation="update",
    summary="",
    diff_ref=None,
    applied=False,
    created_at=None,
):
    change = ChangeSet(
        workspace_id=target.workspace_id,
        reason=reason,
        trigger_type=trigger,
        actor_type="human",
        status="applied" if applied else "review_required",
        risk_level="low" if applied else "medium",
        created_at=created_at or utc_now(),
        operations=[
            ChangeOperation(
                workspace_id=target.workspace_id,
                target_type=target.__tablename__,
                target_id=target.id,
                operation=operation,
                diff_summary=summary,
                diff_ref=diff_ref,
            )
        ],
    )
    session.add(change)
    session.flush()
    return change


def _review(session, change):
    review = ReviewItem(
        workspace_id=change.workspace_id,
        change_set_id=change.id,
        review_type=change.trigger_type,
        status="pending",
        risk_level=change.risk_level,
    )
    session.add(review)
    session.flush()
    return review


def test_search_service_returns_keyword_results_across_read_domains(
    session_factory,
    media_installer_factory,
):
    search_service = SearchService()

    PageService(session_factory).write_page(
        workspace_slug="default",
        slug="search-context",
        title="Search Context",
        body_md="# Search Context\n\nNeedle context body",
        aliases=["Needle Shortcut"],
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/search-source",
            title="Search Source",
            raw_text="# Search Source\n\nNeedle artifact body",
        )
        ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        session.add(
            FeedbackItem(
                workspace_id=workspace.id,
                target_type="library_item",
                target_id=registration.library_item.id,
                body="Needle feedback body",
            )
        )
        actor = audit_actor(workspace.id)
        results = search_service.search(session, workspace.id, "needle", actor=actor)
        feedback_results = search_service.search(
            session, workspace.id, "needle", scope="feedback", actor=actor
        )

    assert {hit.type for hit in results.ranked_results} >= {
        "context_page",
        "library_artifact",
    }
    assert "feedback" not in {hit.type for hit in results.ranked_results}
    [feedback_hit] = feedback_results.ranked_results
    assert feedback_hit.source_ref == {
        "kind": "library_item",
        "id": str(registration.library_item.id),
    }


def test_search_service_change_set_links_review_item_when_available(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        page, _ = _metadata_page(
            session,
            workspace.id,
            slug="needle-review-target",
            title="Needle Review Target",
            body="Needle review target body.",
        )
        change = _change(
            session,
            page,
            "Needle review workflow",
            operation="publish",
            summary="Needle diff",
        )
        review = _review(session, change)
        search = SearchService()
        results = search.search(
            session, workspace.id, "needle", scope="change", actor=_owner(workspace.id)
        )
        all_results = search.search(
            session, workspace.id, "needle", actor=audit_actor(workspace.id)
        )

    [hit] = results.ranked_results
    assert hit.type == "change_set"
    assert hit.source_ref == {"kind": "review_item", "id": str(review.id)}
    assert "change_set" not in {hit.type for hit in all_results.ranked_results}


def test_search_service_change_lane_hides_draft_version_autosave_from_viewer(
    session_factory,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        # The page is readable, but the autosave references its unpublished version.
        page, _ = _metadata_page(
            session,
            workspace.id,
            slug="leak02-search-target",
            title="Leak02 Search Target",
            body="Visible body.",
        )
        draft = _draft(page, 2, "Secret upcoming body.")
        session.add(draft)
        session.flush()
        page.latest_draft_version_id = page.current_version_id = draft.id
        _change(
            session,
            page,
            "page.autosave.draft",
            trigger="page_autosave",
            operation="metadata_patch",
            summary="title -> Zephyr Acquisition Draft Title",
            diff_ref=f"context_page_version:{draft.id}",
            applied=True,
        )
        search = SearchService()
        viewer_results = search.search(
            session,
            workspace.id,
            "Zephyr",
            scope="change",
            actor=_viewer_session(workspace.id),
        )
        owner_results = search.search(
            session, workspace.id, "Zephyr", scope="change", actor=_owner(workspace.id)
        )

    assert viewer_results.ranked_results == []
    assert len(owner_results.ranked_results) == 1


def test_search_service_change_lane_scan_does_not_starve_visible_hit(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        sensitive_agent = add_agent_page(
            session,
            workspace_id=workspace.id,
            category="memory",
            active=True,
            title="Sensitive Memory",
            slug="leak02-sensitive-memory",
            body="# Sensitive",
        )
        sensitive_agent.sensitivity = "private"
        # Fill all 40 candidates before the first readable match.
        for index in range(40):
            _change(
                session,
                sensitive_agent,
                "starve needle hidden",
                trigger="agent_page_update",
                summary="starve needle hidden",
                applied=True,
                created_at=utc_now() - timedelta(seconds=index),
            )
        page, _ = _metadata_page(
            session,
            workspace.id,
            slug="leak02-starve-visible",
            title="Leak02 Starve Visible",
            body="Visible body.",
        )
        visible = _change(
            session,
            page,
            "starve needle visible",
            operation="publish",
            summary="starve needle visible",
            applied=True,
            created_at=utc_now() - timedelta(seconds=120),
        )
        results = SearchService().search(
            session,
            workspace.id,
            "starve needle",
            scope="change",
            limit=10,
            actor=_viewer_session(workspace.id),
        )

    assert visible.id in {hit.id for hit in results.ranked_results}


def test_feedback_search_filters_before_limit(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        old_match = FeedbackItem(
            workspace_id=workspace.id,
            target_type="context_page",
            target_id=uuid4(),
            body="ancient matching needle",
            created_at=utc_now() - timedelta(days=2),
        )
        session.add(old_match)
        session.add_all(
            [
                FeedbackItem(
                    workspace_id=workspace.id,
                    target_type="context_page",
                    target_id=uuid4(),
                    body=f"recent unrelated feedback {index}",
                    created_at=utc_now() - timedelta(minutes=index),
                )
                for index in range(4)
            ]
        )
        results = SearchService().search(
            session=session,
            workspace_id=workspace.id,
            query="matching needle",
            scope="feedback",
            limit=1,
            actor=audit_actor(workspace.id),
        )

    assert [result.id for result in results.ranked_results] == [old_match.id]


def test_feedback_search_requires_audit_visibility(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        feedback = FeedbackItem(
            workspace_id=workspace.id,
            target_type="context_page",
            target_id=uuid4(),
            body="private feedback visibility needle",
        )
        session.add(feedback)
        session.flush()
        search = SearchService()
        read_only = search.search(
            session,
            workspace.id,
            "visibility needle",
            scope="feedback",
            actor=audit_actor(workspace.id, scopes=("mcp:read",)),
        )

    assert read_only.ranked_results == []


def test_change_search_filters_before_limit(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        page, _ = _metadata_page(
            session,
            workspace.id,
            slug="change-search-limit-target",
            title="Change Search Limit Target",
            body="Change search limit target body.",
        )
        old_match = _change(
            session,
            page,
            "ancient matching governance",
            created_at=utc_now() - timedelta(days=2),
        )
        for index in range(4):
            _change(
                session,
                page,
                f"recent unrelated change {index}",
                created_at=utc_now() - timedelta(minutes=index),
            )
        results = SearchService().search(
            session,
            workspace.id,
            "matching governance",
            scope="change",
            actor=_owner(workspace.id),
            limit=1,
        )

    assert [result.id for result in results.ranked_results] == [old_match.id]


def _citation_feedback_hit(session, citation):
    session.add(citation)
    session.flush()
    session.add(
        FeedbackItem(
            workspace_id=citation.workspace_id,
            target_type="context_citation",
            target_id=citation.id,
            body="Needle citation feedback",
        )
    )
    [hit] = (
        SearchService()
        .search(
            session,
            citation.workspace_id,
            "needle citation",
            scope="feedback",
            actor=audit_actor(citation.workspace_id),
        )
        .ranked_results
    )
    return hit


def test_search_service_feedback_links_context_citation_parent_page(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        page, version = _metadata_page(
            session,
            workspace.id,
            slug="citation-parent",
            title="Citation Parent",
            body="Needle source.",
        )
        citation = ContextCitation(
            workspace_id=workspace.id,
            target_kind="context_page_whole",
            target_id=version.id,
            target_location={},
            cited_context_page_version_id=version.id,
            location={},
            citation_type="context_page",
            verification_status="strong",
        )
        hit = _citation_feedback_hit(session, citation)

    assert hit.source_ref == {"kind": "context_page", "id": str(page.id)}


def test_search_service_feedback_links_context_claim_citation_parent_page(
    session_factory,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/citation-source",
            title="Citation Source",
            raw_text="# Citation Source\n\nLibrary evidence.",
        )
        page, version = _metadata_page(
            session,
            workspace.id,
            slug="claim-citation-parent",
            title="Claim Citation Parent",
            body="Claim target.",
        )
        claim = _claim(version, "Claim citation target")
        session.add(claim)
        session.flush()
        citation = ContextCitation(
            workspace_id=workspace.id,
            target_kind="context_claim",
            target_id=claim.id,
            target_location={},
            library_item_version_id=registration.version.id,
            location={},
            citation_type="raw_source",
            verification_status="strong",
        )
        hit = _citation_feedback_hit(session, citation)

    assert hit.source_ref == {"kind": "context_page", "id": str(page.id)}


def test_keyword_search_uses_shared_visibility_for_pending_drafts(session_factory):
    search_service = SearchService()

    page_service = PageService(session_factory)
    drafted = page_service.write_page(
        workspace_slug="default",
        slug="draft-needle-page",
        title="Draft Needle Page",
        page_type="concept",
        body_md="# Draft Needle Page\n\nSharedNeedle LegacyNeedle published body.",
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )
    published = page_service.write_page(
        workspace_slug="default",
        slug="published-needle-page",
        title="Published Needle Page",
        body_md="# Published Needle Page\n\nSharedNeedle published body.",
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        page = session.get(ContextPage, drafted.id)
        draft_body = "# Draft Needle Page\n\nSharedNeedle pending draft body."
        draft_version = _draft(
            page, 2, draft_body, title="Reviewed draft title", page_type="guide"
        )
        other_draft = _draft(
            page,
            3,
            "# Independent draft\n\n" + "SharedNeedle " * 12,
            title="Independent draft title",
            page_type="decision",
        )
        session.add_all([draft_version, other_draft])
        session.flush()
        change = _change(
            session,
            page,
            "Review one of the independent shared drafts",
            trigger="context_update",
            summary="Reviewed draft",
            diff_ref=f"context_page_version:{draft_version.id}",
        )
        review = _review(session, change)
        sync_page_projections(session, page=page, version=draft_version)
        sync_page_projections(session, page=page, version=other_draft)
        draft_version_id = draft_version.id
        other_version_id = other_draft.id
        review_id = review.id
        editor = _user(workspace.id, "editor")
        viewer = _user(workspace.id, "viewer")

        editor_results = search_service.search(
            session, workspace.id, "sharedneedle", scope="context_page", actor=editor
        )
        viewer_results = search_service.search(
            session, workspace.id, "sharedneedle", scope="context_page", actor=viewer
        )
        editor_union = search_service.search(
            session, workspace.id, "legacyneedle", scope="context_page", actor=editor
        )

    page_hits = [hit for hit in editor_results.ranked_results if hit.id == drafted.id]
    assert [hit.version_id for hit in page_hits] == [
        drafted.version_id,
        draft_version_id,
        other_version_id,
    ]
    assert [hit.citation_available for hit in page_hits] == [True, False, False]
    assert [hit.version_status for hit in page_hits] == [
        "published_snapshot",
        "draft",
        "draft",
    ]
    assert [hit.title for hit in page_hits] == [
        "Draft Needle Page",
        "Reviewed draft title",
        "Independent draft title",
    ]
    assert [hit.concept_type for hit in page_hits] == ["concept", "guide", "decision"]
    assert page_hits[0].draft is None
    assert page_hits[1].draft.review.model_dump(mode="json") == {
        "id": str(review_id),
        "status": "pending",
    }
    assert page_hits[2].draft.review is None
    assert page_hits[2].score > page_hits[1].score
    [published_hit] = [
        hit for hit in editor_results.ranked_results if hit.id == published.id
    ]
    assert published_hit.version_id == published.version_id
    assert published_hit.stable_url == f"/p/{workspace.id}/{published.id}"

    assert {(hit.id, hit.version_id) for hit in viewer_results.ranked_results} == {
        (drafted.id, drafted.version_id),
        (published.id, published.version_id),
    }
    assert all(
        hit.citation_available and hit.draft is None
        for hit in viewer_results.ranked_results
    )
    [union_hit] = editor_union.ranked_results
    assert union_hit.id == drafted.id
    assert union_hit.version_id == drafted.version_id

    with session_factory.begin() as session:
        page = session.get(ContextPage, drafted.id)
        for version_id in (draft_version_id, other_version_id):
            version = session.get(ContextPageVersion, version_id)
            version.page_metadata = {
                **version.page_metadata,
                "title": "Draft Needle Page",
            }
        sync_page_projections(session, page=page)
        expected_versions = {drafted.version_id, draft_version_id, other_version_id}
        for query, reason in (
            ("Draft Needle Page", "exact_title"),
            ("draft-needle-page", "exact_slug"),
            ("Draft Needle Pagf", "trigram"),
        ):
            matches = search_service.search(
                session=session,
                workspace_id=page.workspace_id,
                query=query,
                scope="context_page",
                actor=editor,
            )
            page_matches = [hit for hit in matches.ranked_results if hit.id == page.id]
            assert {hit.version_id for hit in page_matches} == expected_versions
            assert {hit.match_reason for hit in page_matches} == {reason}


def test_keyword_candidate_limit_counts_documents_and_keeps_their_versions(
    session_factory,
):
    """Many better-ranked drafts must not evict published evidence or documents."""
    import sqlite3

    from backend.schemas.read import SearchFilters
    from backend.services.retrieval.keyword import KeywordRetriever

    service = SearchService()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        actor = _user(workspace.id, "editor")
        page, published = _metadata_page(
            session,
            workspace.id,
            slug="candidate-alpha",
            title="Candidate Alpha",
            body="CandidateNeedle " + "ordinary filler " * 300,
        )
        page.page_type = "Évaluation"
        published_heads = {page.id: published.id}
        expected_items = {("context_page", page.id, published.id)}
        # More variants than both the old row budget and the deliberately
        # lowered bind limit below exercise document selection and hydration
        # batching without requiring SQLite's usual 32K variables as fixtures.
        for number in range(2, 403):
            draft = _draft(page, number, "CandidateNeedle " * 20)
            session.add(draft)
            session.flush()
            expected_items.add(("context_page", page.id, draft.id))
        claims = [_claim(published, "CandidateNeedle " * 20) for _ in range(401)]
        session.add_all(claims)
        session.flush()
        expected_items.update(
            ("context_claim", claim.id, published.id) for claim in claims
        )
        sync_page_projections(session, page=page)
        for title in ("Beta", "Gamma"):
            _other, version = _metadata_page(
                session,
                workspace.id,
                slug="candidate-" + title.lower(),
                title="Candidate " + title,
                body="CandidateNeedle " + "ordinary filler " * 300,
            )
            _other.page_type = "Évaluation"
            published_heads[_other.id] = version.id
            expected_items.add(("context_page", _other.id, version.id))
        connection = session.connection().connection.driver_connection
        original_limit = connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 400)
        try:
            candidates = KeywordRetriever().retrieve(
                session=session,
                workspace_id=workspace.id,
                query="CandidateNeedle",
                scope="all",
                filters=SearchFilters(context_type=["évaluation"]),
                limit=3,
                actor=actor,
            )
            assert {
                (hit.type, hit.id, hit.version_id) for hit in candidates
            } == expected_items
            citable = service.search(
                session=session,
                workspace_id=workspace.id,
                query="CandidateNeedle",
                scope="context_page",
                limit=3,
                citable_only=True,
                actor=actor,
            )
            assert len(citable.ranked_results) == 3
            assert {
                hit.id: hit.version_id for hit in citable.ranked_results
            } == published_heads
            assert all(
                hit.citation_available and hit.version_status == "published_snapshot"
                for hit in citable.ranked_results
            )
            collected, cursor = [], None
            while True:
                result = service.search(
                    session=session,
                    workspace_id=workspace.id,
                    query="CandidateNeedle",
                    scope="all",
                    limit=3 if cursor is None else 100,
                    cursor=cursor,
                    actor=actor,
                )
                assert result.total_count == len(expected_items)
                collected.extend(
                    (hit.type, hit.id, hit.version_id) for hit in result.ranked_results
                )
                if not result.has_more:
                    break
                assert result.next_cursor is not None and result.next_cursor != cursor
                cursor = result.next_cursor
            assert len(collected) == len(expected_items)
            assert set(collected) == expected_items
        finally:
            connection.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, original_limit)


def test_ask_selects_published_candidates_before_the_document_budget(session_factory):
    from backend.schemas.read import SearchFilters
    from backend.services.ask.service import AskService

    search = SearchService()
    filters = SearchFilters()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        published, version = _metadata_page(
            session,
            workspace.id,
            slug="published-evidence",
            title="Published evidence",
            body="CrowdNeedle " + "ordinary filler " * 300,
        )
        # Distinct draft-only documents fill all twelve keyword candidate
        # slots. Expanding versions within a selected page cannot recover
        # the lower-ranked published document this fixture would otherwise lose.
        for number in range(12):
            _metadata_page(
                session,
                workspace.id,
                slug=f"draft-crowding-{number}",
                title=f"Draft source {number}",
                body="CrowdNeedle " * 20,
                published=False,
            )
        actor = _user(workspace.id, "editor")

        def search_context(*, citable_only=False):
            return search.search(
                session,
                workspace.id,
                "CrowdNeedle",
                scope="context_page",
                limit=3,
                actor=actor,
                filters=filters,
                citable_only=citable_only,
            )

        before = search_context()
        assert before.total_count == 12
        assert all(hit.version_status == "draft" for hit in before.ranked_results)
        citable = search_context(citable_only=True)
        assert [(hit.id, hit.version_id) for hit in citable.ranked_results] == [
            (published.id, version.id)
        ]
        retrieved = AskService(search_service=search).retriever._retrieve(
            session, workspace.id, "CrowdNeedle", actor
        )
        assert retrieved.context_ids == (published.id,)
        assert retrieved.fallback is False
        after = search_context()
        assert [(hit.id, hit.version_id) for hit in after.ranked_results] == [
            (hit.id, hit.version_id) for hit in before.ranked_results
        ]


def test_name_index_resyncs_on_rename_and_title_only_update(session_factory):
    actor = dict(
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )
    page_service = PageService(session_factory)
    created = page_service.write_page(
        workspace_slug="default",
        slug="rename-target",
        title="Rename Target",
        body_md="# Stable Heading\n\nStable body.",
        **actor,
    )

    def name_norms() -> set[str]:
        with session_factory() as session:
            return set(
                session.scalars(
                    select(PageNameIndex.name_norm).where(
                        PageNameIndex.page_id == created.id
                    )
                )
            )

    def exact_title_hit(query: str) -> bool:
        with session_factory() as session:
            results = SearchService().search(
                session, created.workspace_id, query, scope="context_page"
            )
        return any(
            hit.match_reason == "exact_title" and hit.id == created.id
            for hit in results.ranked_results
        )

    with session_factory.begin() as session:
        node_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == created.id,
            )
        )
        TreeService().update_node(
            session,
            created.workspace_id,
            node_id,
            TreeNodeUpdate(display_name="Fresh Tree Title"),
            actor_kind="human",
            actor_id="tester",
        )
    assert "rename target" not in name_norms()
    assert exact_title_hit("Fresh Tree Title")

    created = page_service.read_page(page_id=created.id)

    updated = save_then_publish(
        page_service.update_page,
        page_id=created.id,
        title="Patched Title",
        body_md=created.body_md,
        **actor,
        base_version_id=created.version_id,
        base_content_hash=created.content_hash,
    )
    assert "fresh tree title" not in name_norms()
    assert exact_title_hit("Patched Title")

    opened = page_service.begin_context_edit(
        page_id=created.id,
        workspace_id=created.workspace_id,
        **actor,
        idempotency_key="title-edit",
    )
    autosaved = page_service.autosave_page(
        page_id=created.id,
        workspace_id=created.workspace_id,
        version_id=opened.version_id,
        expected_editing_revision=opened.editing_revision,
        title="Autosaved Title",
        body_md=updated.body_md,
        **actor,
        base_version_id=updated.version_id,
        base_content_hash=updated.content_hash,
        idempotency_key="autosaved-title",
    )
    assert "autosaved title" in name_norms()
    assert not exact_title_hit("Autosaved Title")
    assert exact_title_hit("Patched Title")

    page_service.publish_draft(
        page_id=created.id,
        version_id=autosaved.version_id,
        reason="editor Save",
        publish_despite_findings=False,
        **actor,
        expected_content_hash=autosaved.content_hash,
        expected_references_hash=autosaved.references_hash,
    )
    assert "patched title" not in name_norms()
    assert exact_title_hit("Autosaved Title")


def _extract_source(session, workspace_id, media_installer_factory, **source):
    registration = LibraryService().register_library_item(
        session=session, workspace_id=workspace_id, **source
    )
    ExtractionService(
        media_installer_factory=media_installer_factory
    ).extract_library_item_version(
        session=session, library_item_version_id=registration.version.id
    )
    return registration.library_item


@pytest.mark.parametrize(
    ("title", "expected"), [("Quarterly Report", "Quarterly Report"), (None, "Text")]
)
def test_search_service_artifact_title_uses_parent_item_title(
    session_factory,
    media_installer_factory,
    title,
    expected,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _extract_source(
            session,
            workspace.id,
            media_installer_factory,
            canonical_uri="https://example.com/titled-source",
            title=title,
            raw_text=f"# {title or 'Untitled'}\n\nNeedle artifact body",
        )
        results = SearchService().search(
            session, workspace.id, "needle", scope="library_artifact"
        )
    assert [hit.title for hit in results.ranked_results] == [expected]


def test_search_service_filters_sources_by_connector(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/web-source",
            title="Filtered Source",
            connector_type="web",
            raw_text="filtered body",
        )
        manual = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="file:///manual-source.md",
            title="Filtered Source",
            connector_type="manual_upload",
            raw_text="filtered body",
        )
        results = SearchService().search(
            session,
            workspace.id,
            "filtered",
            scope="library_item",
            filters={"connector_type": ["manual_upload"]},
        )

    assert [result.id for result in results.ranked_results] == [manual.library_item.id]


def test_search_service_restricted_library_items_and_artifacts(
    session_factory,
    media_installer_factory,
):
    service = SearchService()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _extract_source(
            session,
            workspace.id,
            media_installer_factory,
            canonical_uri="https://example.com/restricted-library",
            title="Restricted Source",
            trust_level="restricted",
            raw_text="# Restricted Source\n\nNeedle restricted artifact body",
        )
        anonymous = service.search(session, workspace.id, "needle restricted")
        owner = service.search(
            session, workspace.id, "restricted", actor=_user(workspace.id, "owner")
        )

    kinds = {"library_item", "library_artifact"}
    assert {hit.type for hit in anonymous.ranked_results}.isdisjoint(kinds)
    assert "permission_limited" in anonymous.warnings
    assert {hit.type for hit in owner.ranked_results} >= kinds
    assert owner.permission_note is None
    assert "permission_limited" not in owner.warnings


def test_search_service_excludes_archived_sources_and_artifacts(
    session_factory,
    media_installer_factory,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        item = _extract_source(
            session,
            workspace.id,
            media_installer_factory,
            canonical_uri="https://example.com/archived-source",
            title="Archived Source",
            trust_level="trusted",
            raw_text="# Archived Source\n\nNeedle archived artifact body",
        )
        item.lifecycle_status = "archived"
        results = SearchService().search(session, workspace.id, "needle archived")

    assert {hit.type for hit in results.ranked_results}.isdisjoint(
        {"library_item", "library_artifact"}
    )


def test_search_service_agent_page_snippet_omits_title_and_slug(session_factory):
    search_service = SearchService()

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        add_agent_page(
            session,
            workspace_id=workspace.id,
            title="Release Checklist Prompt",
            slug="release-checklist-prompt",
            body="Needle agent body guidance",
            category="skill",
            active=True,
        )
        results = search_service.search(
            session, workspace.id, "needle", scope="agent_page"
        )
        slug_results = search_service.search(
            session, workspace.id, "release-checklist-prompt", scope="agent_page"
        )
        seeded_results = search_service.search(
            session, workspace.id, "default system", scope="agent_page"
        )

    [hit] = results.ranked_results
    assert hit.snippet == hit.summary == "Needle agent body guidance"
    assert slug_results.ranked_results[0].snippet == "Needle agent body guidance"
    # The seeded agent guide is owner-only.
    assert seeded_results.ranked_results == []


def test_search_service_context_page_snippet_omits_title_slug_and_frontmatter(
    session_factory,
):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _metadata_page(
            session,
            workspace.id,
            slug="onboarding-runbook",
            title="Onboarding Runbook",
            body=(
                "---\ntitle: Onboarding Runbook\nslug: onboarding-runbook\n"
                "type: guide\ntags: []\naliases: [Starter Shortcut]\n---\n\n"
                "Needle context body guidance"
            ),
        )
        results = SearchService().search(
            session, workspace.id, "needle", scope="context_page"
        )
    assert results.ranked_results[0].snippet == "Needle context body guidance"


def test_search_service_entity_lane_uses_page_name_index_and_warnings(session_factory):
    search_service = SearchService()
    PageService(session_factory).write_page(
        workspace_slug="default",
        slug="entity-lane-runbook",
        title="Entity Lane Runbook",
        body_md="# Entity Lane Runbook\n\nBody without the alias phrase",
        aliases=["Symbolic Shortcut"],
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        results = search_service.search(
            session=session,
            workspace_id=workspace.id,
            query="Symbolic Shortcut",
            scope="context_page",
            filters={"tag": ["ignored"], "date_from": "2026-01-01T00:00:00Z"},
        )

        padded = search_service.search(
            session, workspace.id, "  Padded Query  ", scope="context_page"
        )

    [hit] = results.ranked_results
    assert hit.match_reason == "exact_alias"
    assert results.tried_lanes == ["entity"]
    assert hit.matched_name == "Symbolic Shortcut"
    assert "unsupported_filter_date" in results.warnings
    assert padded.raw_query == "  Padded Query  "
    assert padded.normalized_query == "padded query"


def test_zero_hit_payload_includes_low_confidence_nearest_candidates(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        page, _ = _metadata_page(
            session,
            workspace.id,
            slug="concept",
            title="Near concept",
            body="Body",
        )
        result = SearchService().search(
            session, workspace.id, "nearby typo", scope="context_page"
        )

    assert result.ranked_results == []
    assert result.nearest_candidates == [
        {
            "id": str(page.id),
            "kind": "context_page",
            "title": page.title,
            "stable_url": f"/p/{workspace.id}/{page.id}",
            "match_reason": "trigram",
        }
    ]


def test_search_service_entity_lane_refreshes_metadata_only_alias_change(
    session_factory,
):
    page_service = PageService(session_factory)
    metadata = dict(
        workspace_slug="default",
        slug="metadata-projection",
        title="Metadata Projection",
        body_md="# Metadata Projection\n\nStable body",
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000010",
        actor_provenance="browser_session",
    )
    created = page_service.write_page(**metadata, aliases=["Old Shortcut"])
    save_then_publish(
        page_service.write_page,
        **metadata,
        aliases=["Fresh Shortcut"],
        base_version_id=created.version_id,
        base_content_hash=created.content_hash,
    )
    with session_factory() as session:
        [hit] = (
            SearchService()
            .search(
                session, created.workspace_id, "Fresh Shortcut", scope="context_page"
            )
            .ranked_results
        )
    assert (hit.id, hit.match_reason) == (created.id, "exact_alias")


def _metadata_page(session, workspace_id, *, slug, title, body, published=True):
    page = ContextPage(workspace_id=workspace_id, slug=slug, title=title)
    session.add(page)
    session.flush()
    version = ContextPageVersion(
        workspace_id=workspace_id,
        page_id=page.id,
        body_md=body,
        content_hash=calculate_content_hash(body),
        actor_type="human",
        version_status="published_snapshot" if published else "draft",
        created_by_actor_kind="human",
        created_by_actor_id="author",
    )
    session.add(version)
    session.flush()
    page.current_version_id = version.id
    if published:
        page.current_published_version_id = version.id
        page.lifecycle_status = "published"
    else:
        page.latest_draft_version_id = version.id
    session.flush()
    sync_page_projections(session, page=page, version=version)
    # Reproduce a row saved before the prose-only summary rule. Projection
    # sync deliberately recomputes this field for current writes.
    version.nav_description = "- 상태: draft - 작성자: owner"
    session.flush()
    return page, version


def _metadata_node(session, workspace_id, title, *, parent=None, page=None):
    node = WorkspaceTreeNode(
        workspace_id=workspace_id,
        section="context",
        node_kind="page_ref" if page is not None else "folder",
        target_kind="context_page" if page is not None else None,
        target_id=page.id if page is not None else None,
        parent_id=parent.id if parent is not None else None,
        title=title,
        sort_key=title,
    )
    session.add(node)
    session.flush()
    return node


def test_search_metadata_query_count_is_bounded_for_cold_one_and_twenty_results():
    session_factory = make_session_factory()
    results = []
    with session_factory.begin() as session:
        workspace_id = seed_default_workspace(session).id
        folder = _metadata_node(session, workspace_id, "Plans")
        parent, _ = _metadata_page(
            session,
            workspace_id,
            slug="parent",
            title="Parent document",
            body="Parent subject.",
        )
        document = _metadata_node(
            session, workspace_id, parent.title, parent=folder, page=parent
        )
        for index in range(20):
            body = f"# Result {index}\n\n- 상태: draft\n\nSubject {index}."
            page, _ = _metadata_page(
                session,
                workspace_id,
                slug=f"result-{index}",
                title=f"Result {index}",
                body=body,
            )
            _metadata_node(
                session, workspace_id, page.title, parent=document, page=page
            )
            version = _draft(page, 2, body)
            session.add(version)
            session.flush()
            result = RankedResult(
                id=page.id,
                type="context_page",
                title=page.title,
                snippet="",
                score=1,
                citation_available=True,
                version_id=version.id,
            )
            results.append(result)
    editor = ActorContext(
        actor_kind="human", actor_id="reader", workspace_role="editor"
    )
    counts = []
    engine = session_factory.kw["bind"]
    for size in (1, 20):
        statements = []

        def record(_conn, _cursor, statement, *_args, sink=statements):
            sink.append(statement)

        event.listen(engine, "before_cursor_execute", record)
        try:
            with session_factory() as session:
                candidates = SearchService._group_context_versions(
                    session, workspace_id, results[:size], editor
                )
                grouped = candidates.ranked
                SearchService._enrich_context_drafts(
                    session, workspace_id, grouped, editor, candidates.review_states
                )
                assert all(result.draft.parent_version_ids for result in grouped)
                enrich_search_result_metadata(session, workspace_id, grouped, editor)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        counts.append(len(statements))
        assert all(
            result.location == ["Plans", "Parent document"] for result in results[:size]
        )
    # Grouping and metadata enrichment must both remain bounded when the
    # result set grows; draft ancestry is read as IDs in the same batch.
    assert counts[0] == counts[1]


def test_search_metadata_hides_unreadable_ancestor_and_repairs_legacy_summary(
    session_factory,
):
    body = (
        "# Result heading\n\n- 상태: draft\n- 작성자: owner\n\n"
        "**Updated**: today\n\nNeedle subject description.\n\nLater paragraph."
    )
    with session_factory.begin() as session:
        workspace_id = seed_default_workspace(session).id
        root = _metadata_node(session, workspace_id, "Plans")
        leaves = []
        for hidden in (False, True):
            parent, _ = _metadata_page(
                session,
                workspace_id,
                slug=f"parent-{hidden}",
                title="Private parent" if hidden else "Public parent",
                body="Parent subject.",
                published=not hidden,
            )
            parent_node = _metadata_node(
                session, workspace_id, parent.title, parent=root, page=parent
            )
            folder = _metadata_node(
                session, workspace_id, "Nested folder", parent=parent_node
            )
            leaf, version = _metadata_page(
                session,
                workspace_id,
                slug=f"leaf-{hidden}",
                title=f"Result {hidden}",
                body=body,
            )
            _metadata_node(session, workspace_id, leaf.title, parent=folder, page=leaf)
            leaves.append((leaf.id, version.id))
    with session_factory() as session:
        service = SearchService()

        def search(actor):
            return service.search(
                session, workspace_id, "needle", scope="context_page", actor=actor
            )

        payload = search(_user(workspace_id, "viewer"))
        anonymous_payload = search(None)
        editor_payload = search(_user(workspace_id, "editor"))
    hits = {hit.id: hit for hit in payload.ranked_results}
    assert hits[leaves[0][0]].location == ["Plans", "Public parent", "Nested folder"]
    assert hits[leaves[1][0]].location is None
    assert "Private parent" not in payload.model_dump_json()
    assert "Private parent" not in anonymous_payload.model_dump_json()
    assert all(hit.summary == "Needle subject description." for hit in hits.values())
    with session_factory() as session:
        # Search cleanup never mutates the stored legacy summaries.
        assert all(
            session.get(ContextPageVersion, version_id).nav_description.startswith(
                "- 상태"
            )
            for _, version_id in leaves
        )
    private_hit = next(
        hit for hit in editor_payload.ranked_results if hit.id == leaves[1][0]
    )
    assert private_hit.location == ["Plans", "Private parent", "Nested folder"]


def test_search_service_paginates_ranked_results_with_cursor(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        for index in range(4):
            _metadata_page(
                session,
                workspace.id,
                slug=f"uniqueneedle-{index}",
                title=f"uniqueneedle Page {index}",
                body=f"uniqueneedle Page {index} body",
            )
        service = SearchService()

        def search(cursor):
            return service.search(
                session,
                workspace.id,
                "uniqueneedle",
                scope="context_page",
                limit=2,
                cursor=cursor,
            )

        first = search(None)
        last = search(first.next_cursor)
        assert first.total_count == 4 and first.has_more
        # A full last page must not promise an empty one after it.
        assert not last.has_more and last.next_cursor is None
        assert (
            len({hit.id for page in (first, last) for hit in page.ranked_results}) == 4
        )
        restarted = search("not-a-real-cursor")
        assert [hit.id for hit in restarted.ranked_results] == [
            hit.id for hit in first.ranked_results
        ]
