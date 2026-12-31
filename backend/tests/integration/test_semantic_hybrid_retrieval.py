import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.app.settings import Settings
from backend.llm.embedding import DeterministicEmbedding
from backend.models.chunk import ContentChunk
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.library import (
    LibraryArtifact,
    LibraryArtifactConversionDetail,
    LibraryAttempt,
    LibraryAttemptConversionDetail,
    LibraryItem,
    LibraryItemVersion,
    LibraryRun,
    LibraryRunConversionDetail,
)
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.schemas.read import SearchFilters
from backend.services.context.page_service import sync_page_projections
from backend.services.indexing import DbNativeIndexer
from backend.services.indexing.fts5 import sync_library_doc_sources
from backend.services.retrieval.hybrid import HybridRetriever
from backend.services.retrieval.keyword import KeywordRetriever
from backend.services.retrieval.semantic import SemanticRetriever
from backend.services.search.service import SearchService
from backend.services.vector_store import BruteForceVectorStore
from backend.tests.conftest import captured_log_messages

pytestmark = pytest.mark.integration


def _actor(role="editor"):
    return ActorContext(
        actor_kind="human",
        actor_id=str(uuid4()),
        token_kind="session",
        scopes=(),
        workspace_role=role,
    )


def _ws(session):
    return session.scalar(select(Workspace).where(Workspace.slug == "default")).id


def _publish(
    session, workspace_id, slug, title, body, scope="published", page_type="concept"
):
    page = ContextPage(
        workspace_id=workspace_id, slug=slug, title=title, page_type=page_type
    )
    session.add(page)
    session.flush()
    version = ContextPageVersion(
        workspace_id=workspace_id,
        page_id=page.id,
        version_no=1,
        body_md=body,
        content_hash=f"h{uuid4().hex[:8]}",
        actor_type="human",
        created_by_actor_kind="human",
        created_by_actor_id="t",
        version_status="published_snapshot" if scope == "published" else "draft",
    )
    session.add(version)
    session.flush()
    page.current_version_id = version.id
    if scope == "published":
        page.current_published_version_id = version.id
    else:
        page.latest_draft_version_id = version.id
    sync_page_projections(session, page=page, version=version)
    return page


def _conversion_run(session, version):
    workspace_id = version.workspace_id
    run = LibraryRun(
        workspace_id=workspace_id,
        library_item_version_id=version.id,
        stage="conversion",
        run_seq=1,
        reason="initial",
        status="completed",
        provider_chain_json=[],
        policy_revision="test",
        output_schema_version="1",
        idempotency_key=f"test:{version.id}",
    )
    run.conversion_detail = LibraryRunConversionDetail(
        error_fallback_matrix_json={},
        per_provider_budget_json={},
        total_budget_json={},
    )
    session.add(run)
    session.flush()
    return run


def _artifact(session, version, run, body, chain_index=0):
    attempt = LibraryAttempt(
        workspace_id=version.workspace_id,
        run_id=run.id,
        library_item_version_id=version.id,
        stage="conversion",
        provider_id=f"test.converter.{chain_index}",
        provider_version="1",
        provider_spi_version="1.0",
        config_hash=f"config-{chain_index}",
        input_sha256="a" * 64,
        output_schema_version="1",
        status="completed",
        chain_index=chain_index,
    )
    attempt.conversion_detail = LibraryAttemptConversionDetail(
        manual_retry_disposition=None,
        disposition_reason=None,
    )
    session.add(attempt)
    session.flush()
    artifact = LibraryArtifact(
        workspace_id=version.workspace_id,
        library_item_version_id=version.id,
        attempt_id=attempt.id,
        stage="conversion",
        blob_workspace_id=version.workspace_id,
        blob_id=uuid4(),
        blob_epoch=1,
        role="markdown",
        kind="markdown",
        media_type="text/markdown",
        content_sha256=hashlib.sha256(body.encode()).hexdigest(),
        byte_size=len(body.encode()),
        ordinal=0,
    )
    artifact.conversion_detail = LibraryArtifactConversionDetail(
        is_complete=True,
        index_text=body,
    )
    session.add(artifact)
    session.flush()
    return artifact


def _library_version(session, item, version_no, status):
    version = LibraryItemVersion(
        workspace_id=item.workspace_id,
        library_item_id=item.id,
        version_no=version_no,
        content_hash=f"h{uuid4().hex[:8]}",
        raw_storage_ref="inline://raw",
        processing_status=status,
    )
    session.add(version)
    session.flush()
    item.current_version_id = version.id
    return version


def _publish_library(
    session,
    workspace_id,
    *,
    uri,
    title,
    body,
    connector_type="upload",
    ready=False,
    status="completed",
):
    item = LibraryItem(
        workspace_id=workspace_id,
        connector_type=connector_type,
        uri=uri,
        title=title,
        lifecycle_status="ready" if ready else "registered",
    )
    session.add(item)
    session.flush()
    version = _library_version(session, item, 1, status)
    run = _conversion_run(session, version)
    artifact = _artifact(session, version, run, body)
    version.selected_conversion_attempt_id = artifact.attempt_id
    if ready:
        item.current_ready_version_id = version.id
    session.flush()
    return item, version, run, artifact


def _retrieve(retriever, session, workspace_id, query, actor, *, limit=5, filters=None):
    return retriever.retrieve(
        session=session,
        workspace_id=workspace_id,
        query=query,
        scope="all",
        filters=filters or SearchFilters(),
        limit=limit,
        actor=actor,
    )


def _retrieval(*, hybrid=False, embedder=None):
    store = BruteForceVectorStore()
    embedder = embedder or DeterministicEmbedding(dim=128)
    indexer = DbNativeIndexer(embedder=embedder, vector_store=store)
    semantic = SemanticRetriever(embedder=embedder, vector_store=store)
    if hybrid:
        return indexer, HybridRetriever(keyword=KeywordRetriever(), semantic=semantic)
    return indexer, semantic


def _check_projections(session, item, artifact, included, excluded):
    sync_library_doc_sources(session, item)
    indexer, _ = _retrieval()
    indexer.index(session=session, source_kind="library_item", source_id=item.id)
    keyword = KeywordRetriever()
    hits = _retrieve(keyword, session, item.workspace_id, included, _actor())
    assert [hit.id for hit in hits] == [artifact.id]
    assert not _retrieve(keyword, session, item.workspace_id, excluded, _actor())
    texts = session.scalars(
        select(ContentChunk.chunk_text).where(ContentChunk.document_id == item.id)
    ).all()
    assert any(included in text for text in texts)
    assert all(excluded not in text for text in texts)


def test_library_projections_keep_ready_a_when_latest_b_is_pending(session_factory):
    with session_factory.begin() as session:
        item, _, _, artifact = _publish_library(
            session,
            _ws(session),
            uri="upload://ready-a-pending-b.md",
            title="Ready A Pending B",
            body="canonicalreadymarker",
            ready=True,
        )
        pending = _library_version(session, item, 2, "converting")
        _artifact(
            session, pending, _conversion_run(session, pending), "pendingonlymarker"
        )
        _check_projections(
            session, item, artifact, "canonicalreadymarker", "pendingonlymarker"
        )


def test_library_projections_exclude_unselected_attempt_artifacts(session_factory):
    with session_factory.begin() as session:
        item, version, run, artifact = _publish_library(
            session,
            _ws(session),
            uri="upload://selected-attempt.md",
            title="Selected Attempt",
            body="# Converted\n\nselectedattemptmarker",
            ready=True,
            status="ready",
        )
        _artifact(
            session, version, run, "# Converted\n\nrejectedattemptmarker", chain_index=1
        )
        _check_projections(
            session, item, artifact, "selectedattemptmarker", "rejectedattemptmarker"
        )


def test_semantic_retriever_finds_relevant_concept(session_factory):
    indexer, semantic = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        alpha = _publish(
            session,
            wsid,
            "alpha",
            "Alpha",
            "# Alpha\n\nquantum entanglement physics superposition topic",
        )
        beta = _publish(
            session,
            wsid,
            "beta",
            "Beta",
            "# Beta\n\ncooking pasta recipe kitchen tomato",
        )
        indexer.index(session=session, source_kind="context_page", source_id=alpha.id)
        indexer.index(session=session, source_kind="context_page", source_id=beta.id)

        results = _retrieve(
            semantic, session, wsid, "quantum entanglement physics", _actor()
        )
    assert results[0].id == alpha.id
    assert results[0].entity_ref["kind"] == "context_page"
    assert results[0].entity_ref["id"] == str(alpha.id)
    assert results[0].stable_url == f"/p/{wsid}/{alpha.id}"
    assert results[0].heading_path
    assert results[0].source_ref["kind"] == "content_chunk"


def test_semantic_retriever_draft_visibility(session_factory):
    indexer, semantic = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        draft = _publish(
            session,
            wsid,
            "wip",
            "Wip",
            "# Wip\n\nconfidential draft alpha content secret",
            scope="draft",
        )
        indexer.index(session=session, source_kind="context_page", source_id=draft.id)

        editor_hits = _retrieve(
            semantic, session, wsid, "confidential draft alpha", _actor("editor")
        )
        viewer_hits = _retrieve(
            semantic, session, wsid, "confidential draft alpha", _actor("viewer")
        )
    assert any(h.id == draft.id for h in editor_hits)
    assert all(h.id != draft.id for h in viewer_hits)


def test_hybrid_fuses_keyword_and_semantic(session_factory):
    indexer, hybrid = _retrieval(hybrid=True)

    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session,
            wsid,
            "needle",
            "Needle",
            "# Needle\n\nfindable needle keyword and semantic content",
        )
        published_id = page.current_published_version_id
        # The existing two-lane fixture also needs a second version of the
        # same document: page-only fusion would silently discard that draft.
        draft = ContextPageVersion(
            workspace_id=wsid,
            page_id=page.id,
            parent_version_id=published_id,
            version_no=2,
            body_md="# Needle draft\n\nfindable needle shared draft content",
            content_hash=f"h{uuid4().hex[:8]}",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id="t",
            version_status="draft",
            page_metadata={"title": "Needle draft title", "page_type": "guide"},
        )
        session.add(draft)
        session.flush()
        sync_page_projections(session, page=page, version=draft)
        draft_id = draft.id
        indexer.index(session=session, source_kind="context_page", source_id=page.id)
        results = _retrieve(hybrid, session, wsid, "needle", _actor())
    # Each version is found by both lanes and collapses to one hit of its own.
    assert len(results) == 2
    assert {(hit.id, hit.version_id) for hit in results} == {
        (page.id, published_id),
        (page.id, draft_id),
    }
    [draft_hit] = [hit for hit in results if hit.version_id == draft_id]
    assert draft_hit.title == "Needle draft title"
    assert draft_hit.concept_type == "guide"
    assert not draft_hit.citation_available
    [published_hit] = [hit for hit in results if hit.version_id == published_id]
    assert published_hit.citation_available


def test_hybrid_keyword_representative_keeps_outline_location(session_factory):
    indexer, hybrid = _retrieval(hybrid=True)
    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session,
            wsid,
            "hybrid-location",
            "Hybrid Location",
            "# Root\n\nintro\n\n## Hybrid Section\n\nhybridlocationmarker body",
        )
        indexer.index(session=session, source_kind="context_page", source_id=page.id)
        results = _retrieve(hybrid, session, wsid, "hybridlocationmarker", _actor())

    [result] = [item for item in results if item.id == page.id]
    assert result.source_ref == {
        "kind": "context_page_version",
        "id": str(result.version_id),
    }
    assert result.heading_path == ["Root", "Hybrid Section"]
    assert result.section_id == "hybrid-section"
    assert result.version_id is not None


class RecordingEmbedding(DeterministicEmbedding):
    def embed(self, request):
        self.texts = request.texts
        return super().embed(request)


def test_search_preserves_semantic_query_case_and_reports_fallback(session_factory):
    embedder = RecordingEmbedding(dim=128)
    indexer, semantic = _retrieval(embedder=embedder)
    search_service = SearchService(retrievers=[semantic])

    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session,
            wsid,
            "semantic-target",
            "Semantic Target",
            "# Semantic Target\n\nMixedCaseNeedle appears in this body.",
        )
        indexer.index(
            session=session,
            source_kind="context_page",
            source_id=page.id,
        )
        results = search_service.search(
            session=session,
            workspace_id=wsid,
            query="  MixedCaseNeedle  ",
            scope="context_page",
            retrieval_mode="semantic",
            actor=_actor(),
        )

    assert embedder.texts == ["MixedCaseNeedle"]
    assert results.ranked_results[0].id == page.id
    assert "semantic_fallback_used" in results.warnings
    with session_factory() as session:
        keyword_results = SearchService().search(
            session=session,
            workspace_id=wsid,
            query="MixedCaseNeedle",
            scope="context_page",
            retrieval_mode="keyword",
            actor=_actor(),
        )
    assert keyword_results.ranked_results
    assert "semantic_fallback_used" not in keyword_results.warnings


def test_hybrid_preserves_semantic_query_case(session_factory):
    embedder = RecordingEmbedding(dim=128)
    _, hybrid = _retrieval(hybrid=True, embedder=embedder)
    search_service = SearchService(retrievers=[hybrid])

    with session_factory.begin() as session:
        wsid = _ws(session)
        results = search_service.search(
            session=session,
            workspace_id=wsid,
            query="  MiXeDCase Token  ",
            scope="context_page",
            retrieval_mode="hybrid",
            actor=_actor(),
        )

    assert embedder.texts == ["MiXeDCase Token"]
    assert "semantic_fallback_used" not in results.warnings


def test_semantic_excludes_archived_library_item(session_factory):
    """H3: semantic/hybrid must hide archived/hidden Library items (the index
    keeps their chunks because archiving enqueues no remove)."""
    indexer, semantic = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        item, _, _, _ = _publish_library(
            session,
            wsid,
            uri="upload://archivable.md",
            title="Archivable",
            body="archivable special marker reference body content",
        )
        indexer.index(session=session, source_kind="library_item", source_id=item.id)

        query = "archivable special marker"
        before = _retrieve(semantic, session, wsid, query, _actor())
        assert any(r.type == "library_item" for r in before)

        # Archive in place — the chunk stays in the index; the query-time filter
        # must drop it.
        item.lifecycle_status = "archived"
        session.flush()
        after = _retrieve(semantic, session, wsid, query, _actor())
    assert all(r.type != "library_item" for r in after)


def test_semantic_excludes_archived_context_page_without_reindex(session_factory):
    indexer, semantic = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session,
            wsid,
            "archived-context",
            "Archived Context",
            "# Archived Context\n\nretained semantic marker body",
        )
        indexer.index(session=session, source_kind="context_page", source_id=page.id)
        assert _retrieve(semantic, session, wsid, "retained semantic marker", _actor())

        page.lifecycle_status = "archived"
        session.flush()
        after = _retrieve(semantic, session, wsid, "retained semantic marker", _actor())

    assert all(result.id != page.id for result in after)


def test_indexer_does_not_recreate_archived_context_chunks(session_factory):
    indexer, _ = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session,
            wsid,
            "archived-reindex",
            "Archived Reindex",
            "# Archived Reindex\n\nprojection should stay absent",
        )
        indexer.index(session=session, source_kind="context_page", source_id=page.id)
        chunks = select(ContentChunk.id).where(ContentChunk.document_id == page.id)
        assert session.scalar(chunks) is not None

        page.lifecycle_status = "archived"
        indexer.index(session=session, source_kind="context_page", source_id=page.id)
        assert session.scalar(chunks) is None


def test_keyword_relaxes_korean_question(session_factory):
    keyword = KeywordRetriever()
    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session,
            wsid,
            "rollback-window",
            "Rollback Window",
            "# Rollback Window\n\nThe rollback window is 30 minutes. "
            "롤백 기간은 30분입니다.",
        )
        korean = _retrieve(
            keyword, session, wsid, "롤백 기간은 얼마인가요?", _actor("viewer")
        )
    assert any(result.id == page.id for result in korean)


def test_semantic_returns_full_window_for_pagination(session_factory):
    """L1: the retriever must not cap at ``limit`` — the dispatcher paginates,
    so a small limit must still yield the full top-K window."""
    indexer, semantic = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        for i in range(4):
            page = _publish(
                session,
                wsid,
                f"p{i}",
                f"P{i}",
                f"# P{i}\n\nshared findable concept token body {i}",
            )
            indexer.index(
                session=session, source_kind="context_page", source_id=page.id
            )
        results = _retrieve(
            semantic,
            session,
            wsid,
            "shared findable concept token",
            _actor(),
            limit=3,
        )
    assert len(results) > 3


def test_semantic_warns_when_index_holds_only_a_different_model(session_factory):
    store = BruteForceVectorStore()
    indexer = DbNativeIndexer(
        embedder=DeterministicEmbedding(dim=64, model="model-a"), vector_store=store
    )
    semantic = SemanticRetriever(
        embedder=DeterministicEmbedding(dim=64, model="model-b"), vector_store=store
    )

    with session_factory.begin() as session:
        wsid = _ws(session)
        page = _publish(
            session, wsid, "stale", "Doc", "# Doc\n\nfindable content body here"
        )
        indexer.index(session=session, source_kind="context_page", source_id=page.id)
        with captured_log_messages("dtxwiki.retrieval.semantic") as warnings:
            results = _retrieve(semantic, session, wsid, "findable content", _actor())

    assert results == []
    assert warnings


def test_semantic_retrieval_applies_library_filters(session_factory):
    indexer, semantic = _retrieval()

    with session_factory.begin() as session:
        wsid = _ws(session)
        upload, _, _, _ = _publish_library(
            session,
            wsid,
            uri="upload://a.md",
            title="Uploaded",
            body="shared lib confusable marker reference body content",
            connector_type="upload",
        )
        web, _, _, _ = _publish_library(
            session,
            wsid,
            uri="web://b",
            title="WebDoc",
            body="shared lib confusable marker reference body content",
            connector_type="web",
        )
        indexer.index(session=session, source_kind="library_item", source_id=upload.id)
        indexer.index(session=session, source_kind="library_item", source_id=web.id)
        hits = _retrieve(
            semantic,
            session,
            wsid,
            "shared lib confusable marker reference",
            _actor(),
            filters=SearchFilters(connector_type=["upload"]),
            limit=10,
        )
    titles = [h.title for h in hits if h.type == "library_item"]
    assert "Uploaded" in titles
    assert "WebDoc" not in titles


def test_hybrid_retrieval_does_not_leak_semantic_filter_misses(session_factory):
    indexer, hybrid = _retrieval(hybrid=True)

    with session_factory.begin() as session:
        wsid = _ws(session)
        overview = _publish(
            session,
            wsid,
            "h-ov",
            "HOverview",
            "# HOverview\n\nhybrid shared marker reference body content",
            page_type="overview",
        )
        concept = _publish(
            session,
            wsid,
            "h-co",
            "HConcept",
            "# HConcept\n\nhybrid shared marker reference body content",
            page_type="concept",
        )
        indexer.index(
            session=session, source_kind="context_page", source_id=overview.id
        )
        indexer.index(session=session, source_kind="context_page", source_id=concept.id)
        hits = _retrieve(
            hybrid,
            session,
            wsid,
            "hybrid shared marker reference",
            _actor(),
            filters=SearchFilters(context_type=["overview"]),
            limit=10,
        )
    paths = [h.id for h in hits]
    assert overview.id in paths
    # The concept page would leak through the semantic lane without the fix.
    assert concept.id not in paths


def test_create_app_settings_enable_semantic_search():
    from types import SimpleNamespace

    from backend.app.main import create_app
    from backend.app.state import get_search_service_from_app

    app = create_app(
        settings=Settings(embedding_provider="deterministic", embedding_dim=64)
    )
    service = get_search_service_from_app(SimpleNamespace(app=app))
    assert service.supported_modes() == ["hybrid", "keyword", "semantic"]
