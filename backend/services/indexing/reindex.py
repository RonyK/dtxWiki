"""Rebuild all derived search and navigation projections for a workspace."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.container import DatabaseProvider
from backend.models.chunk import ContentChunk
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.library import LibraryItem
from backend.repositories.workspace_scoped import select_in_workspace
from backend.services.agent.delegated_tasks import produce_folder_summary_tasks
from backend.services.context.links import configured_self_origins
from backend.services.context.page_service import sync_page_projections
from backend.services.graph.workspace_graph_capability import (
    usage_relation_signals_enabled,
)
from backend.services.indexing.edge_registry import rebuild_edge_projection
from backend.services.retrieval.protocol import Indexer


def reindex_workspace(
    database_provider: DatabaseProvider,
    indexer: Indexer,
    workspace_id: UUID,
) -> dict[str, int]:
    """Rebuild transactional projections, then the configured index planes."""
    # The owner's usage-signal switch lives on the control plane.
    with database_provider.control_session_factory()() as control_session:
        usage_signals = usage_relation_signals_enabled(control_session, workspace_id)
    with database_provider.session_for(workspace_id).begin() as session:
        pages = session.scalars(
            select(ContextPage)
            .where(ContextPage.workspace_id == workspace_id)
            .order_by(ContextPage.id)
            .with_for_update()
        ).all()
        page_ids = [page.id for page in pages]
        item_ids = session.scalars(
            select(LibraryItem.id).where(
                LibraryItem.workspace_id == workspace_id,
                LibraryItem.lifecycle_status == "ready",
            )
        ).all()
        synced_versions = 0
        for page in pages:
            live_versions = _live_context_versions(session, page)
            if not live_versions:
                sync_page_projections(
                    session,
                    page=page,
                    version=None,
                    record_graph_observations=False,
                    sync_graph_edges=False,
                    self_origins=configured_self_origins(database_provider.settings),
                )
            for version in live_versions:
                sync_page_projections(
                    session,
                    page=page,
                    version=version,
                    record_graph_observations=False,
                    sync_graph_edges=False,
                    self_origins=configured_self_origins(database_provider.settings),
                )
                synced_versions += 1
        # Reindex is the source-backed recovery path even when derived repair
        # jobs exhausted their retries. Rebuild counters/cursors first, then
        # publish all edge kinds together without an intermediate revision.
        from backend.services.graph.co_access import rebuild_co_access_pairs

        rebuild_co_access_pairs(
            session,
            workspace_id,
            usage_signals_enabled=usage_signals,
            sync_projection=False,
        )
        edge_counts = rebuild_edge_projection(
            session, workspace_id, usage_signals_enabled=usage_signals
        )
        delegated = produce_folder_summary_tasks(session, workspace_id)
        counts = {
            "context_pages": len(page_ids),
            "context_versions": synced_versions,
            "library_items": len(item_ids),
            "edge_projections": sum(edge_counts.values()),
            "delegated_tasks": delegated,
        }
    index_counts = indexer.rebuild(workspace_id=workspace_id)
    counts["pruned_orphans"] = index_counts.get("pruned_orphans", 0)
    counts["search_documents"] = sum(
        value for key, value in index_counts.items() if key != "pruned_orphans"
    )
    return counts


def _live_context_versions(
    session: Session,
    page: ContextPage,
) -> list[ContextPageVersion]:
    return list(
        session.scalars(
            select_in_workspace(
                ContextPageVersion,
                workspace_id=page.workspace_id,
                conditions=(
                    ContextPageVersion.page_id == page.id,
                    (ContextPageVersion.version_status == "draft")
                    | (ContextPageVersion.id == page.current_published_version_id),
                ),
            )
        )
    )


def prune_orphan_chunks(session: Session, workspace_id: UUID) -> int:
    """Delete content chunks whose parent document no longer exists.

    ``content_chunk.document_id`` is polymorphic (a Context page OR a Library
    item), so no FK cascade is possible; deleting a page/item leaves its chunks
    (and, absent this, their vectors) behind. Reindex reconciles them here — the
    ``chunk_embedding`` rows cascade via their FK on chunk delete. Returns the
    number of chunks removed.
    """
    live_page_ids = set(
        session.scalars(
            select(ContextPage.id).where(ContextPage.workspace_id == workspace_id)
        ).all()
    )
    live_item_ids = set(
        session.scalars(
            select(LibraryItem.id).where(LibraryItem.workspace_id == workspace_id)
        ).all()
    )
    removed = 0
    for chunk in session.scalars(
        select(ContentChunk).where(ContentChunk.workspace_id == workspace_id)
    ).all():
        live_ids = (
            live_page_ids if chunk.document_kind == "context_page" else live_item_ids
        )
        if chunk.document_id not in live_ids:
            session.delete(chunk)
            removed += 1
    session.flush()
    return removed


def rebuild_local_projections(session, *, self_origins=frozenset()):
    """Refresh local search/link rows after an upgrade, without embedding I/O."""
    from backend.models.agent import AgentPage
    from backend.models.workspace import Workspace
    from backend.services.indexing.fts5 import (
        sync_agent_page_doc_sources,
        sync_library_doc_sources,
    )

    for workspace_id in session.scalars(select(Workspace.id)):
        for page in session.scalars(
            select_in_workspace(
                ContextPage,
                workspace_id=workspace_id,
            )
        ):
            live = _live_context_versions(session, page)
            for version in live or [None]:
                sync_page_projections(
                    session,
                    page=page,
                    version=version,
                    record_graph_observations=False,
                    self_origins=self_origins,
                )
        for item in session.scalars(
            select_in_workspace(
                LibraryItem,
                workspace_id=workspace_id,
            )
        ):
            sync_library_doc_sources(session, item)
        for page in session.scalars(
            select_in_workspace(
                AgentPage,
                workspace_id=workspace_id,
            )
        ):
            sync_agent_page_doc_sources(session, page)
