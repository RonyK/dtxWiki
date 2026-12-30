"""Actor-visible display metadata for a single, already paginated search window."""

from uuid import UUID

from sqlalchemy.orm import Session

from backend.models.context import ContextPage, ContextPageVersion
from backend.policy.auth import ActorContext
from backend.repositories.workspace_scoped import (
    join_in_workspace,
    select_in_workspace,
)
from backend.schemas.read import RankedResult
from backend.services.indexing.doc_source import (
    context_page_properties,
    properties_excerpt,
)
from backend.services.workspace.tree_locations import visible_target_locations
from backend.utils.page_frontmatter import derive_nav_description


def enrich_search_result_metadata(
    session: Session,
    workspace_id: UUID,
    results: list[RankedResult],
    actor: ActorContext | None,
) -> None:
    """Batch ancestors by depth, with the same visibility closure as the tree.

    Body text comes from retrieval hydration, including for legacy rows whose
    stored nav_description still contains metadata. Nothing is backfilled.
    Query count depends on ancestor depth and kinds, never the window size.
    """
    for result in results:
        if result._summary_markdown is not None:
            result.summary = derive_nav_description(result._summary_markdown)
    target_results: dict[tuple[str, UUID], list[RankedResult]] = {}
    for result in results:
        if result.type in {
            "context_page",
            "library_item",
            "library_artifact",
            "agent_page",
        }:
            target_results.setdefault((result.type, result.id), []).append(result)
            if result._location_fallback is not None:
                target_results.setdefault(result._location_fallback, []).append(result)
    if not target_results:
        return
    locations = visible_target_locations(session, workspace_id, target_results, actor)
    for result in results:
        direct = (result.type, result.id)
        key = direct if direct in locations else result._location_fallback
        if key in locations:
            result.location = locations[key]


def attach_page_properties(
    session: Session,
    workspace_id: UUID,
    results: list[RankedResult],
    *,
    limit: int = 1000,
) -> None:
    """Give each Context page the properties of the very version it was found in."""
    wanted: dict[UUID, list[RankedResult]] = {}
    for result in results:
        if result.type == "context_page" and result.version_id:
            wanted.setdefault(result.version_id, []).append(result)
    if not wanted:
        return
    statement = join_in_workspace(
        select_in_workspace(
            ContextPageVersion,
            workspace_id=workspace_id,
            conditions=(ContextPageVersion.id.in_(wanted),),
        ),
        ContextPageVersion,
        ContextPage,
        workspace_id=workspace_id,
        on=ContextPageVersion.page_id == ContextPage.id,
    ).with_only_columns(ContextPageVersion, ContextPage)
    for version, page in session.execute(statement):
        excerpt = properties_excerpt(context_page_properties(page, version), limit)
        for result in wanted[version.id]:
            result._properties = excerpt
