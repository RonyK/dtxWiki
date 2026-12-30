from uuid import uuid4

import pytest
from sqlalchemy import select, update

from backend.models.context import ContextPageVersion
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.schemas.tree import TreeFolderCreateRequest
from backend.services.read.index_refs import format_index_ref
from backend.services.read.okf import build_workspace_index
from backend.services.read.okf_index import (
    GET_INDEX_NODE_TOKEN_BUDGET,
    build_routing_index,
    estimate_index_tokens,
)
from backend.services.workspace.tree_projection import TreeProjection
from backend.services.workspace.tree_service import TreeService, section_root_node

pytestmark = pytest.mark.integration


def test_index_token_budget_per_node():
    # The maximum Unicode title alone exceeds the old 64-token header reserve.
    workspace_id = uuid4()
    root_id, folder_id = uuid4(), uuid4()

    def folder(node_id, title, slug, parent_id, summary="x"):
        return WorkspaceTreeNode(
            id=node_id,
            workspace_id=workspace_id,
            section="context",
            node_kind="folder",
            title=title,
            slug=slug,
            parent_id=parent_id,
            sort_key=slug,
            nav_summary=summary,
        )

    root = folder(root_id, "Context", "context", None)
    target = folder(folder_id, "한" * 80, "r", root_id)
    children = [
        folder(uuid4(), "나" * 80, f"folder-{i}", folder_id, "글" * 132 + "a" * 28)
        for i in range(50)
    ]
    nodes = {node.id: node for node in [root, target, *children]}
    projection = TreeProjection(nodes, set(nodes))
    projection._children = {root_id: [target], folder_id: children}
    document = build_routing_index(
        None,
        workspace_id,
        actor=None,
        workspace_slug="default",
        node=format_index_ref("folder", folder_id),
        projection=projection,
    )
    assert estimate_index_tokens(document.markdown) <= GET_INDEX_NODE_TOKEN_BUDGET
    assert document.overflow == len(children) - len(document.entries)
    assert f"\n\n…and {document.overflow} more" in document.markdown


def test_golden_pages_reachable_within_three_hops(page_service):
    tree = TreeService()
    with page_service.session_factory.begin() as session:
        workspace_id = session.scalar(
            select(Workspace.id).where(Workspace.slug == "default")
        )
        root = section_root_node(session, workspace_id, "context")

        def folder(parent, slug):
            return tree.create_folder(
                session=session,
                workspace_id=workspace_id,
                request=TreeFolderCreateRequest(
                    parent_id=parent.id, section="context", title=slug, slug=slug
                ),
                actor_kind="human",
                actor_id="tester",
            )

        domain = folder(root, "domain-0")
        area = folder(domain, "area-0-0")

    pages = [
        page_service.write_page(
            workspace_slug="default",
            slug=f"doc-0-0-{i:02d}",
            title=f"Doc 0-0-{i:02d}",
            body_md="Reference document covering operational procedures in detail.",
            placement_parent_node_id=area.id,
            actor_kind="human",
            actor_id="tester",
            actor_provenance="browser_session",
        )
        for i in range(42)
    ]
    with page_service.session_factory() as session:

        def render(node):
            return build_workspace_index(
                session, workspace_id, actor=None, workspace_slug="default", node=node
            )

        domain_ref = format_index_ref("folder", domain.id)
        area_ref = format_index_ref("folder", area.id)
        assert f"]({domain_ref})" in render("/context")
        assert f"]({area_ref})" in render(domain_ref)
        page_ref = format_index_ref("context", pages[0].id)
        assert f"- [Doc 0-0-00]({page_ref}) — " in render(area_ref)

        path = "/context/domain-0/area-0-0"
        leaf = render(path)
        assert leaf.count("](dtxwiki://index/context/") == len(pages)
        assert "…and" not in leaf

        # The same leaf must truncate on token cost before reaching fanout.
        session.execute(
            update(ContextPageVersion)
            .where(ContextPageVersion.id.in_([page.version_id for page in pages]))
            .values(nav_description="가" * 160)
        )
        truncated = render(path)
        assert estimate_index_tokens(truncated) <= GET_INDEX_NODE_TOKEN_BUDGET
        assert "…and" in truncated
