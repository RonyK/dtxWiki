import os
import sys
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.converters.external_protocol import ExternalProcessConverter
from backend.models.agent import AgentPage, AgentPageVersion
from backend.models.audit import AuditEvent
from backend.models.bundle import AgentInputBundle, AgentInputBundleItem
from backend.models.context import ContextPage
from backend.models.coverage import KnowledgeCoverageGap
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import MCPClient, Workspace
from backend.schemas.read import SEARCH_QUERY_MAX_LENGTH
from backend.services.context.public_page_exposure import grant_public_page_exposure
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.tests.conftest import authenticate_test_client_in_workspace
from backend.tests.utils.context_git import save_then_publish
from backend.utils.page_frontmatter import parse_page_frontmatter

_CONVERTER_HEALTH_READY: set = set()
# Mirrors the inherited-environment allowlist in ``_run_bounded``.
_CONVERTER_ENV_NAMES = ("LANG", "LC_ALL", "SYSTEMROOT", "WINDIR")


def _is_bundled_host(command) -> bool:
    return (
        len(command) == 5
        and command[0] == sys.executable
        and command[1:4] == ("-m", "backend.worker.converter_host", "--converter")
    )


@pytest.fixture
def cached_converter_health(monkeypatch):
    """Run each bundled converter's health handshake once per module and worker.

    Every per-test container builds a fresh ``ConverterRegistry`` whose first
    readiness check spawns the converter subprocess (~0.26 s). Tests that only
    consume the readiness result opt in; handshake, mismatch and failure
    behavior stays covered, uncached, by ``test_converter_adapters.py``. Only
    the first-party bundled host (``<python> -m backend.worker.converter_host
    --converter <id>``) is cached, and only a ready result is remembered, keyed
    by command, descriptor, timeout and the environment values the subprocess
    inherits. Every other provider runs the real healthcheck unchanged.
    """

    real = ExternalProcessConverter.healthcheck

    def _healthcheck(self, *, timeout_seconds=5.0):
        if not _is_bundled_host(self._command):
            return real(self, timeout_seconds=timeout_seconds)
        key = (
            self._command,
            self._descriptor,
            timeout_seconds,
            tuple(os.environ.get(name) for name in _CONVERTER_ENV_NAMES),
        )
        if key in _CONVERTER_HEALTH_READY:
            return True, None
        result = real(self, timeout_seconds=timeout_seconds)
        if result == (True, None):
            _CONVERTER_HEALTH_READY.add(key)
        return result

    monkeypatch.setattr(ExternalProcessConverter, "healthcheck", _healthcheck)


def make_client(
    page_service, email: str = "test@example.com", *, role: str = "owner"
) -> TestClient:
    client = TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
            ),
            page_service=page_service,
        )
    )
    workspace_id = authenticate_test_client_in_workspace(
        client,
        page_service.session_factory,
        email=email,
        workspace_slug="default",
        role=role,
    )
    with page_service.session_factory.begin() as session:
        session.get(Workspace, UUID(workspace_id)).labs_policy = {
            "ask_enabled": True,
            "agent_enabled": True,
        }
    return client


def _create_published_page(
    client: TestClient,
    workspace_id: str,
    *,
    title: str,
    body_md: str,
    slug: str | None = None,
    page_service=None,
) -> dict:
    """Publish for link indexing and optionally set a known wikilink slug."""
    pages_url = f"/api/v1/workspaces/{workspace_id}/context/pages"
    created = client.post(pages_url, json={"title": title, "body_md": ""})
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    published = save_then_publish(
        client.patch,
        f"{pages_url}/{data['id']}",
        json={
            "title": title,
            "body_md": body_md,
            "base_version_id": data["version_id"],
            "base_content_hash": data["content_hash"],
            "expected_editing_revision": data["editing_revision"],
        },
    )
    assert published.status_code == 200, published.text
    page = published.json()["data"]
    if slug is not None:
        assert page_service is not None
        with page_service.session_factory.begin() as session:
            session.get(ContextPage, UUID(page["id"])).slug = slug
        page["slug"] = slug
    return page


def _workspace_id(client: TestClient) -> str:
    return client.get("/api/v1/workspaces").json()["data"]["current_workspace_id"]


def _issue_pat(client: TestClient, workspace_id: str) -> str:
    issued = client.post(
        "/api/v1/auth/tokens",
        json={
            "workspace_grants": [{"workspace_id": workspace_id}],
            "name": "read-scope-mcp:read",
            "scopes": ["mcp:read"],
        },
    )
    assert issued.status_code in {200, 201}, issued.text
    token = issued.json()["data"]["plain_token"]
    client.cookies.clear()
    return token


def test_agent_reader_bundle_inventory_exposes_state_and_expiry(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    with page_service.session_factory.begin() as session:
        workspace = session.get(Workspace, UUID(workspace_id))
        agent_page = session.scalar(
            select(AgentPage).where(AgentPage.workspace_id == workspace.id)
        )
        mcp_client = session.scalar(
            select(MCPClient).where(MCPClient.workspace_id == workspace.id)
        )
        now = datetime.now(UTC)
        bundle = AgentInputBundle(
            workspace_id=workspace.id,
            client_id=mcp_client.id,
            task_intent="reader inventory",
            token_budget=2048,
            status="used",
            ttl_seconds=3600,
            valid_until=now + timedelta(hours=1),
            invalidation_keys={},
            used_at=now,
        )
        session.add(bundle)
        session.flush()
        session.add(
            AgentInputBundleItem(
                workspace_id=bundle.workspace_id,
                bundle_id=bundle.id,
                source_kind="agent_page",
                agent_page_version_id=agent_page.current_active_version_id,
                category_or_type=agent_page.category,
                priority=1,
                included_reason="always_policy",
            )
        )
        agent_page_id = agent_page.id
        bundle_id = bundle.id
        valid_until = bundle.valid_until

    response = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{agent_page_id}/bundles"
    )

    assert response.status_code == 200, response.text
    (item,) = response.json()["data"]
    assert item["bundle_id"] == str(bundle_id)
    assert item["status"] == "used"
    assert item["valid_until"] == valid_until.isoformat().replace("+00:00", "Z")
    assert item["expired_at"] is None
    assert item["included"] is True


def test_read_only_owner_pat_cannot_read_sensitive_agent_page_body_or_diff(
    page_service,
):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    listed = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages?category=agent_guide"
    )
    assert listed.status_code == 200
    page = listed.json()["data"][0]
    page_id = page["id"]
    version_id = page["current_active_version_id"]

    token = _issue_pat(client, workspace_id)
    headers = {"Authorization": f"Bearer {token}"}
    detail = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}",
        headers=headers,
    )
    diff = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}/diff"
        f"?from_version_id={version_id}&to_version_id={version_id}",
        headers=headers,
    )

    for response in (detail, diff):
        assert response.status_code == 403
        assert response.json()["error_code"] == "workspace_role_insufficient"


def _agent_versions(client, workspace_id, original, current):
    pages = f"/api/v1/workspaces/{workspace_id}/agent/pages"
    persona = {
        "category": "persona",
        "title": "Research Persona",
        "slug": "research-persona",
    }
    created = client.post(
        pages,
        json={**persona, "body_markdown": original, "reason": "create persona"},
    )
    assert created.status_code == 201
    page_id = created.json()["data"]["agent_page_id"]
    v1 = created.json()["data"]["draft_version_id"]
    updated = client.post(
        f"{pages}/{page_id}/draft",
        json={
            **persona,
            "base_version_id": v1,
            "body_markdown": current,
            "reason": "update persona",
        },
    )
    assert updated.status_code == 200
    return page_id, v1, updated.json()["data"]["draft_version_id"]


def test_read_api_diffs_and_restores_agent_versions(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    page_id, v1, v2 = _agent_versions(
        client,
        workspace_id,
        "# Research Persona\n\nOriginal",
        "# Research Persona\n\nCurrent",
    )

    diff = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}/diff"
        f"?from_version_id={v1}&to_version_id={v2}",
    )
    assert diff.status_code == 200
    diff_data = diff.json()["data"]
    assert diff_data["from_version_no"] == 1
    assert diff_data["to_version_no"] == 2
    assert "-Original" in diff_data["lines"]
    assert "+Current" in diff_data["lines"]

    missing = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}/diff"
        f"?from_version_id=00000000-0000-0000-0000-0000000ffff1&to_version_id={v2}",
    )
    assert missing.status_code == 404
    assert missing.json()["error_code"] == "not_found"

    # Budget exception: restoring a historical exact ref is a distinct input
    # from an authored save, which would normalize it before the reader sees
    # it. Reuse this lifecycle to verify REST enrichment preserves stored bytes.
    from backend.services.read.index_refs import format_index_ref

    with page_service.session_factory.begin() as session:
        folder_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.workspace_id == UUID(workspace_id),
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.parent_id.is_(None),
            )
        )
        historical_ref = format_index_ref("folder", folder_id)
        historical_body = (
            f"# Research Persona\n\nOriginal\n[Historical]({historical_ref})\n"
        )
        session.get(AgentPageVersion, UUID(v1)).body_markdown = historical_body
    restored = client.post(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}/restore",
        json={"version_id": v1},
    )
    assert restored.status_code == 200
    v3 = restored.json()["data"]["draft_version_id"]
    assert v3 not in {v1, v2}

    draft = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}?version=draft",
    )
    assert draft.status_code == 200
    draft_data = draft.json()["data"]
    assert draft_data["body_markdown"] == historical_body
    assert draft_data["link_targets"] == [
        {
            "locator": historical_ref,
            "href": f"/workspaces/{workspace_id}/context/folders/{folder_id}",
            "state": "ok",
            "target_page_id": None,
        }
    ]
    assert draft_data["version_info"]["version_id"] == v3
    assert draft_data["version_info"]["version_no"] == 3
    assert draft_data["version_info"]["version_status"] == "draft"


def test_diff_agent_versions_422_when_bodies_exceed_size_limit(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    page_id, v1, v2 = _agent_versions(
        client, workspace_id, "x" * 150_000, "y" * 150_000
    )

    diff = client.get(
        f"/api/v1/workspaces/{workspace_id}/agent/pages/{page_id}/diff"
        f"?from_version_id={v1}&to_version_id={v2}",
    )
    assert diff.status_code == 422
    assert diff.json()["error_code"] == "validation_failed"


def test_graph_query_bounds_seed_title_and_accepts_as_of(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    long_title = "Long graph seed " + ("x" * 220)
    created = _create_published_page(
        client,
        workspace_id,
        title=long_title,
        body_md="# Long graph seed title",
    )
    endpoint = f"/api/v1/workspaces/{workspace_id}/graph/query"
    seed = [{"kind": "context_page", "id": created["id"]}]

    plain = client.post(endpoint, json={"seeds": seed})
    assert plain.status_code == 200, plain.text
    seed_node = next(node for node in plain.json()["data"]["nodes"] if node["is_seed"])
    assert seed_node["label"] == long_title[:200]

    as_of = client.post(
        endpoint,
        json={
            "seeds": seed,
            "time": {"mode": "as_of", "as_of": "2026-08-04T00:00:00Z"},
        },
    )

    assert as_of.status_code == 200, as_of.text


def test_read_api_exposes_context_changes_and_search(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    created = _create_published_page(
        client,
        workspace_id,
        title="API Context",
        body_md="# API Context\n\nNeedle body",
        slug="api-context",
        page_service=page_service,
    )

    # Context is the main reading surface for these pages, so it must expose
    # the page-level web-publication flag instead of forcing the UI to make a
    # second generic PageReader request.
    with page_service.session_factory() as session:
        page = session.get(ContextPage, UUID(created["id"]))
        assert page is not None
        assert page.current_published_version_id is not None
        grant_public_page_exposure(
            page,
            scope="unlisted_web",
            version_id=page.current_published_version_id,
        )
        session.commit()

    context_pages = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages",
    )
    assert context_pages.status_code == 200
    assert context_pages.json()["data"][0]["slug"] == "api-context"
    assert context_pages.json()["data"][0]["is_public"] is True

    context_page = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages/{created['id']}",
    )
    assert context_page.status_code == 200
    assert context_page.json()["data"]["is_public"] is True
    assert (
        parse_page_frontmatter(context_page.json()["data"]["body_md"]).body
        == "# API Context\n\nNeedle body"
    )

    linked = _create_published_page(
        client,
        workspace_id,
        title="API Context Linker",
        body_md="# API Context Linker\n\nSee [[api-context]].",
    )
    neighbors = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages/{created['id']}/neighbors",
    )
    assert neighbors.status_code == 200
    (backlink,) = neighbors.json()["data"]["backlinks"]
    assert backlink["id"] == linked["id"]
    assert backlink["stable_url"] == f"/p/{workspace_id}/{linked['id']}"
    assert backlink["edge_kind"] == "wikilink"
    assert backlink["direction"] == "in"

    graph = client.post(
        f"/api/v1/workspaces/{workspace_id}/graph/query",
        json={
            "seeds": [{"kind": "context_page", "id": created["id"]}],
            "edge_kinds": ["wikilink"],
            "layers": ["knowledge"],
        },
    )
    assert graph.status_code == 200, graph.text
    graph_data = graph.json()["data"]
    assert {node["entity_id"] for node in graph_data["nodes"]} == {
        created["id"],
        linked["id"],
    }
    assert [edge["edge_kind"] for edge in graph_data["edges"]] == ["wikilink"]

    changes = client.get(
        f"/api/v1/workspaces/{workspace_id}/changesets"
        f"?target_type=context_page&target_id={created['id']}&include_diff=true",
    )
    assert changes.status_code == 200
    assert changes.json()["data"]["changesets"][0]["status"] == "applied"

    advisory = client.post(
        f"/api/v1/workspaces/{workspace_id}/search",
        json={
            "query": "needle",
            "scope": "context_page",
            "filters": {"tag": ["not-yet-supported"]},
        },
    )
    assert advisory.status_code == 200
    assert advisory.json()["data"]["warnings"] == ["unsupported_filter_tag"]
    assert advisory.json()["data"]["ranked_results"][0]["type"] == "context_page"
    (warning,) = advisory.json()["envelope"]["warnings"]
    assert warning["code"] == "unsupported_filter_tag"

    unsupported = client.post(
        f"/api/v1/workspaces/{workspace_id}/search",
        json={"query": "needle", "retrieval_mode": "semantic"},
    )
    assert unsupported.status_code == 422
    assert unsupported.json()["error_code"] == "unsupported_retrieval_mode"

    overlong = client.post(
        f"/api/v1/workspaces/{workspace_id}/search",
        json={"query": "x" * (SEARCH_QUERY_MAX_LENGTH + 1)},
    )
    assert overlong.status_code == 422
    capabilities = client.get(f"/api/v1/workspaces/{workspace_id}/search/capabilities")
    assert capabilities.json()["data"] == {"supported_retrieval_modes": ["keyword"]}

    no_hit = client.post(
        f"/api/v1/workspaces/{workspace_id}/search",
        json={"query": "zzzz rest coverage gap", "scope": "context_page"},
    )
    assert no_hit.status_code == 200
    assert no_hit.json()["data"]["ranked_results"] == []
    assert "coverage_gap_recorded" in no_hit.json()["data"]["warnings"]
    with page_service.session_factory() as session:
        gap = (
            session.query(KnowledgeCoverageGap)
            .filter_by(
                workspace_id=UUID(workspace_id),
                surface="search_rest",
            )
            .one()
        )
    assert gap.query_norm == "zzzz rest coverage gap"


def _context_folder(client, workspace_id, title, slug, **options):
    created = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes",
        json={"section": "context", "title": title, "slug": slug, **options},
    )
    assert created.status_code == 201
    return created.json()["data"]


def test_read_api_creates_tree_folder(page_service):
    from backend.scripts.seed_dev import seed_default_workspace

    client = make_client(page_service)
    workspace_id = _workspace_id(client)

    folder = _context_folder(client, workspace_id, "Research", "research")
    assert folder["node_kind"] == "folder"
    assert folder["target_id"] is None
    assert folder["can_have_children"] is True

    duplicate = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes",
        json={"section": "context", "title": "Research again", "slug": "research"},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error_code"] == "duplicate_slug_under_parent"

    library_folder = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes",
        json={"section": "library", "title": "Library Drafts"},
    )
    assert library_folder.status_code == 201, library_folder.text
    assert library_folder.json()["data"]["section"] == "library"
    assert library_folder.json()["data"]["node_kind"] == "folder"

    with page_service.session_factory.begin() as session:
        foreign_workspace = seed_default_workspace(
            session,
            slug="tree-parent-foreign",
            title="Tree Parent Foreign",
        )
        foreign_context_root = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == foreign_workspace.id,
                WorkspaceTreeNode.slug == "context",
            )
        )
        assert foreign_context_root is not None
        foreign_parent_id = str(foreign_context_root.id)

    foreign_parent = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes",
        json={
            "parent_id": foreign_parent_id,
            "section": "context",
            "title": "Foreign Parent Child",
        },
    )
    assert foreign_parent.status_code == 404
    assert foreign_parent.json()["error_code"] == "not_found"


def test_read_api_deletes_tree_node_as_archived(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)

    parent = _context_folder(client, workspace_id, "Archive Parent", "archive-parent")
    child = _context_folder(
        client, workspace_id, "Archive Child", "archive-child", parent_id=parent["id"]
    )

    deleted = client.delete(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{parent['id']}",
    )

    assert deleted.status_code == 200
    assert deleted.json()["data"]["visibility_status"] == "archived"
    tree = client.get(f"/api/v1/workspaces/{workspace_id}/tree?section=context")
    assert tree.status_code == 200
    node_ids = {node["id"] for node in tree.json()["data"]["nodes"]}
    assert parent["id"] not in node_ids
    assert child["id"] not in node_ids

    context_root = next(
        node for node in tree.json()["data"]["nodes"] if node["slug"] == "context"
    )
    system = client.delete(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{context_root['id']}",
    )
    assert system.status_code == 403
    assert system.json()["error_code"] == "system_tree_node_protected"


def test_read_api_rejects_tree_mutations_for_workspace_viewer(page_service):
    owner = make_client(page_service)
    viewer = make_client(page_service, email="tree-viewer@example.com", role="viewer")
    workspace_id = _workspace_id(owner)
    parent = _context_folder(owner, workspace_id, "Parent", "parent")
    target = _context_folder(owner, workspace_id, "Target", "target")

    renamed = viewer.patch(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{parent['id']}",
        json={"display_name": "Viewer Rename"},
    )
    moved = viewer.post(
        f"/api/v1/workspaces/{workspace_id}/tree/move",
        json={
            "node_id": parent["id"],
            "new_parent_id": target["id"],
            "reason": "viewer should not move tree nodes",
        },
    )
    deleted = viewer.delete(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{parent['id']}",
    )

    assert renamed.status_code == 403
    assert renamed.json()["error_code"] == "workspace_role_insufficient"
    assert moved.status_code == 403
    assert moved.json()["error_code"] == "workspace_role_insufficient"
    assert deleted.status_code == 403
    assert deleted.json()["error_code"] == "workspace_role_insufficient"


def test_draft_only_context_page_is_hidden_from_viewer(page_service):
    """Neighbors, graph, the has_draft filter and page activity each gate a
    draft-only page on draft-read capability; one shared draft covers all."""
    owner = make_client(page_service)
    viewer = make_client(
        page_service, email="neighbors-viewer@example.com", role="viewer"
    )
    workspace_id = _workspace_id(owner)

    draft = owner.post(
        f"/api/v1/workspaces/{workspace_id}/context/pages",
        json={
            "title": "Neighbors Draft Only",
            "page_type": "concept",
            "body_md": "# Neighbors Draft Only\n\nPrivate draft.",
        },
    )
    assert draft.status_code == 201
    page_id = draft.json()["data"]["id"]

    owner_result = owner.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages/{page_id}/neighbors"
    )
    viewer_result = viewer.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages/{page_id}/neighbors"
    )
    graph_request = {
        "seeds": [{"kind": "context_page", "id": page_id}],
    }
    owner_graph = owner.post(
        f"/api/v1/workspaces/{workspace_id}/graph/query",
        json=graph_request,
    )
    viewer_graph = viewer.post(
        f"/api/v1/workspaces/{workspace_id}/graph/query",
        json=graph_request,
    )

    assert owner_result.status_code == 200
    assert viewer_result.status_code == 404
    assert viewer_result.json()["error_code"] == "not_found"
    assert owner_graph.status_code == 200
    assert viewer_graph.status_code == 404
    assert viewer_graph.json()["error_code"] == "not_found"

    owner_drafts = owner.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages?has_draft=true"
    )
    assert owner_drafts.status_code == 200
    assert [item["title"] for item in owner_drafts.json()["data"]] == [
        "Neighbors Draft Only"
    ]
    assert owner_drafts.json()["total"] == 1
    viewer_drafts = viewer.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages?has_draft=true"
    )
    assert viewer_drafts.status_code == 403
    assert viewer_drafts.json()["error_code"] == "scope_denied"
    invalid = owner.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages?has_draft=maybe"
    )
    assert invalid.status_code == 422

    owner_activity = owner.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages/{page_id}/activity"
    )
    viewer_activity = viewer.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages/{page_id}/activity"
    )
    assert owner_activity.status_code == 200
    owner_items = owner_activity.json()["data"]["items"]
    assert owner_items
    actors = [item["actor"] for item in owner_items if item["actor"] is not None]
    assert actors
    assert all(actor["actor_id"] is None for actor in actors)
    assert all(actor["display_name"].strip() for actor in actors)
    assert any(actor["is_current_user"] is True for actor in actors)
    assert viewer_activity.status_code == 404
    assert viewer_activity.json()["error_code"] == "not_found"


def test_read_api_reorders_tree_siblings(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)

    alpha = _context_folder(client, workspace_id, "Alpha", "alpha")["id"]
    bravo = _context_folder(client, workspace_id, "Bravo", "bravo")["id"]
    charlie = _context_folder(client, workspace_id, "Charlie", "charlie")["id"]

    def relative_order() -> list[str]:
        nodes = client.get(
            f"/api/v1/workspaces/{workspace_id}/tree?section=context"
        ).json()["data"]["nodes"]
        ordered = sorted(
            (node for node in nodes if node["id"] in {alpha, bravo, charlie}),
            key=lambda node: (node["sort_key"], node["title"], node["id"]),
        )
        return [node["id"] for node in ordered]

    assert relative_order() == [alpha, bravo, charlie]

    moved_up = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": charlie, "direction": "up"},
    )
    assert moved_up.status_code == 200, moved_up.text
    assert relative_order() == [alpha, charlie, bravo]

    moved_down = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": charlie, "direction": "down"},
    )
    assert moved_down.status_code == 200, moved_down.text
    assert relative_order() == [alpha, bravo, charlie]

    # Alpha is the first user folder, directly below the system "Inbox"; moving
    # it up must be refused so system folders stay pinned at the top.
    blocked = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": alpha, "direction": "up"},
    )
    assert blocked.status_code == 403
    assert blocked.json()["error_code"] == "system_tree_node_protected"

    # A system node itself is never reordered.
    agent_nodes = client.get(
        f"/api/v1/workspaces/{workspace_id}/tree?section=agent"
    ).json()["data"]["nodes"]
    system_node = next(
        node
        for node in agent_nodes
        if node["is_system_node"] and node["parent_id"] is not None
    )
    system = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": system_node["id"], "direction": "up"},
    )
    assert system.status_code == 403
    assert system.json()["error_code"] == "system_tree_node_protected"

    # The anchor form places a node directly before or after a sibling.
    before = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": charlie, "anchor_node_id": alpha, "placement": "before"},
    )
    assert before.status_code == 200, before.text
    assert relative_order() == [charlie, alpha, bravo]

    after = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": charlie, "anchor_node_id": bravo, "placement": "after"},
    )
    assert after.status_code == 200, after.text
    assert relative_order() == [alpha, bravo, charlie]


def test_read_api_anchor_under_another_parent_moves_to_that_position(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)

    def create(title, slug, **options):
        return _context_folder(client, workspace_id, title, slug, **options)["id"]

    folder = create("Cross Folder", "cross-folder")
    first = create("Cross First", "cross-first", parent_id=folder)
    second = create("Cross Second", "cross-second", parent_id=folder)
    outside = create("Cross Outside", "cross-outside")

    def place(node_id: str, anchor_id: str, placement: str):
        return client.post(
            f"/api/v1/workspaces/{workspace_id}/tree/reorder",
            json={
                "node_id": node_id,
                "anchor_node_id": anchor_id,
                "placement": placement,
            },
        )

    def children(parent_id: str) -> list[str]:
        nodes = client.get(
            f"/api/v1/workspaces/{workspace_id}/tree?section=context"
        ).json()["data"]["nodes"]
        ordered = sorted(
            (node for node in nodes if node["parent_id"] == parent_id),
            key=lambda node: (node["sort_key"], node["title"], node["id"]),
        )
        return [node["id"] for node in ordered]

    root_id = client.get(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes/{folder}"
    ).json()["data"]["parent_id"]

    into = place(outside, second, "before")
    assert into.status_code == 200, into.text
    assert children(folder) == [first, outside, second]
    with page_service.session_factory() as session:
        audits = session.scalars(
            select(AuditEvent).where(
                AuditEvent.target_id == UUID(outside),
                AuditEvent.action.in_(("tree.node.move", "tree.node.reorder")),
            )
        ).all()
    # Recorded as the same move the Move dialog writes, not a sibling reorder.
    assert [(audit.action, audit.payload["new_parent_id"]) for audit in audits] == [
        ("tree.node.move", folder)
    ]
    assert audits[0].payload["previous_parent_path"][-1]["id"] == root_id
    assert audits[0].payload["new_parent_path"][-1] == {
        "id": folder,
        "title": "Cross Folder",
    }

    out = place(first, folder, "after")
    assert out.status_code == 200, out.text
    top_level = children(root_id)
    assert top_level[top_level.index(folder) + 1] == first

    cycle = place(folder, outside, "after")
    assert cycle.status_code in {403, 404}, cycle.text
    assert children(folder) == [outside, second]


def test_read_api_anchor_reorder_cannot_cross_system_node(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    alpha = _context_folder(client, workspace_id, "Alpha", "alpha")["id"]
    charlie = _context_folder(client, workspace_id, "Charlie", "charlie")["id"]

    # Put Inbox between two ordinary siblings so neither endpoint is protected.
    with page_service.session_factory.begin() as session:
        inbox = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.workspace_id == UUID(workspace_id),
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.is_system_node.is_(True),
                WorkspaceTreeNode.parent_id.is_not(None),
            )
        )
        alpha_node = session.get(WorkspaceTreeNode, UUID(alpha))
        inbox.sort_key, alpha_node.sort_key = alpha_node.sort_key, inbox.sort_key
        inbox_id = str(inbox.id)
        inbox_sort_key_before = inbox.sort_key

    def relative_order() -> list[str]:
        nodes = client.get(
            f"/api/v1/workspaces/{workspace_id}/tree?section=context"
        ).json()["data"]["nodes"]
        ordered = sorted(
            (node for node in nodes if node["id"] in {alpha, inbox_id, charlie}),
            key=lambda node: (node["sort_key"], node["title"], node["id"]),
        )
        return [node["id"] for node in ordered]

    assert relative_order() == [alpha, inbox_id, charlie]

    crossing = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={"node_id": charlie, "anchor_node_id": alpha, "placement": "before"},
    )
    assert crossing.status_code == 403, crossing.text
    assert crossing.json()["error_code"] == "system_tree_node_protected"

    assert relative_order() == [alpha, inbox_id, charlie]
    with page_service.session_factory() as session:
        assert (
            session.get(WorkspaceTreeNode, UUID(inbox_id)).sort_key
            == inbox_sort_key_before
        )


def test_read_api_reorder_rejects_ambiguous_or_ineligible_anchor(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    moving = _context_folder(client, workspace_id, "Moving", "moving")
    sibling = _context_folder(client, workspace_id, "Sibling", "sibling")
    other_section = _context_folder(
        client, workspace_id, "Agent", "agent-folder", section="agent"
    )
    context_nodes = client.get(
        f"/api/v1/workspaces/{workspace_id}/tree?section=context"
    ).json()["data"]["nodes"]
    system_sibling = next(
        node
        for node in context_nodes
        if node["is_system_node"] and node["parent_id"] == moving["parent_id"]
    )

    ambiguous = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={
            "node_id": moving["id"],
            "direction": "up",
            "anchor_node_id": sibling["id"],
            "placement": "before",
        },
    )
    assert ambiguous.status_code == 422

    for anchor_id in (other_section["id"], system_sibling["id"]):
        refused = client.post(
            f"/api/v1/workspaces/{workspace_id}/tree/reorder",
            json={
                "node_id": moving["id"],
                "anchor_node_id": anchor_id,
                "placement": "before",
            },
        )
        assert refused.status_code in {403, 404}, refused.text

    created_workspace = client.post(
        "/api/v1/workspaces",
        json={"title": "Anchor Other Workspace", "slug": "anchor-other-workspace"},
    )
    assert created_workspace.status_code == 201, created_workspace.text
    other_workspace_id = created_workspace.json()["data"]["id"]
    other_workspace_anchor = _context_folder(
        client, other_workspace_id, "Other Workspace Anchor", "other-workspace-anchor"
    )
    wrong_workspace = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={
            "node_id": moving["id"],
            "anchor_node_id": other_workspace_anchor["id"],
            "placement": "before",
        },
    )
    assert wrong_workspace.status_code == 404

    with page_service.session_factory.begin() as session:
        hidden = session.get(WorkspaceTreeNode, UUID(sibling["id"]))
        assert hidden is not None
        hidden.visibility_status = "archived"
    invisible = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={
            "node_id": moving["id"],
            "anchor_node_id": sibling["id"],
            "placement": "after",
        },
    )
    assert invisible.status_code in {403, 404}


def test_read_api_anchor_reorder_noop_and_single_audit(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    first, second, last = [
        _context_folder(client, workspace_id, word, word.lower())["id"]
        for word in ("One", "Two", "Four")
    ]
    node_uuids = [UUID(node_id) for node_id in (first, second, last)]

    def sort_keys() -> dict[str, str]:
        with page_service.session_factory() as session:
            rows = session.scalars(
                select(WorkspaceTreeNode).where(WorkspaceTreeNode.id.in_(node_uuids))
            ).all()
            return {str(row.id): row.sort_key for row in rows}

    before_noop_keys = sort_keys()
    noop = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={
            "node_id": second,
            "anchor_node_id": first,
            "placement": "after",
        },
    )
    assert noop.status_code == 200, noop.text
    assert sort_keys() == before_noop_keys

    def audit_count():
        with page_service.session_factory() as session:
            return session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(AuditEvent.action == "tree.node.reorder")
            )

    audits_before = audit_count()
    moved = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/reorder",
        json={
            "node_id": last,
            "anchor_node_id": first,
            "placement": "before",
        },
    )
    assert moved.status_code == 200, moved.text
    assert audit_count() == audits_before + 1


def _register_extracted_item(
    page_service, workspace_id: UUID, media_installer_factory, *, trust_level="unknown"
) -> tuple[str, str, str]:
    with page_service.session_factory.begin() as session:
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace_id,
            canonical_uri="https://example.com/cited",
            title="cited.md",
            trust_level=trust_level,
            raw_text="# Cited\n\nBody",
        )
        artifact = ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        return (
            str(registration.library_item.id),
            str(registration.version.id),
            str(artifact.id),
        )


def test_read_api_deletes_referenced_library_item_with_tombstone(
    page_service, media_installer_factory
):
    from backend.models.base import utc_now
    from backend.models.context import ContextCitation, ContextPageVersion
    from backend.models.library import LibraryItemTombstone
    from backend.models.review import ReviewItem

    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    item_id, version_id, artifact_id = _register_extracted_item(
        page_service, UUID(workspace_id), media_installer_factory
    )
    with page_service.session_factory.begin() as session:
        mcp_client = session.scalar(
            select(MCPClient).where(MCPClient.workspace_id == UUID(workspace_id))
        )
        page = ContextPage(
            workspace_id=UUID(workspace_id),
            slug="cited-page",
            title="Cited Page",
            page_type="overview",
        )
        session.add(page)
        session.flush()
        page_version = ContextPageVersion(
            workspace_id=page.workspace_id,
            page_id=page.id,
            version_no=1,
            body_md="See @cite{cited-source}.",
            content_hash="hash-cited",
            actor_type="user",
            created_by_actor_kind="user",
            created_by_actor_id="tester",
        )
        session.add(page_version)
        session.flush()
        page.current_version_id = page_version.id
        bundle = AgentInputBundle(
            workspace_id=UUID(workspace_id),
            client_id=mcp_client.id,
            task_intent="uses source slated for deletion",
            token_budget=2048,
            status="generated",
            ttl_seconds=3600,
            valid_until=utc_now(),
            invalidation_keys={},
        )
        session.add(bundle)
        session.flush()
        session.add(
            AgentInputBundleItem(
                workspace_id=bundle.workspace_id,
                bundle_id=bundle.id,
                source_kind="library_artifact_excerpt",
                library_artifact_id=UUID(artifact_id),
                priority=1,
                included_reason="test bundle reference",
            )
        )
        session.add(
            ContextCitation(
                workspace_id=page_version.workspace_id,
                target_kind="context_page",
                target_id=page_version.id,
                target_location={},
                location={"line": 1},
                snippet="cited line",
                citation_type="raw_source",
                verification_status="weak",
                created_via="cite_tool",
                library_item_version_id=UUID(version_id),
            )
        )
        page_id = str(page.id)
        page_version_id = str(page_version.id)

    # Regression: the reference resolves to the citing page (the old filter kept
    # only target_kind == "context_page" and treated target_id as a page id).
    refs = client.get(
        f"/api/v1/workspaces/{workspace_id}/library/items/{item_id}/references"
    )
    assert refs.status_code == 200
    assert [ref["id"] for ref in refs.json()["data"]] == [page_id]

    deleted = client.delete(
        f"/api/v1/workspaces/{workspace_id}/library/items/{item_id}"
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deleted"] is True

    listing = client.get(f"/api/v1/workspaces/{workspace_id}/library/items")
    assert all(item["id"] != item_id for item in listing.json()["data"])

    tombstones = client.get(f"/api/v1/workspaces/{workspace_id}/library/tombstones")
    assert tombstones.status_code == 200
    assert any(
        row["library_item_id"] == item_id and row["title"] == "cited.md"
        for row in tombstones.json()["data"]
    )

    with page_service.session_factory() as session:
        assert session.scalars(select(ContextCitation)).all() == []
        assert session.scalars(select(AgentInputBundleItem)).all() == []
        tombstone_rows = session.scalars(
            select(LibraryItemTombstone).where(
                LibraryItemTombstone.library_item_id == UUID(item_id)
            )
        ).all()
        assert len(tombstone_rows) == 1
        (citation,) = tombstone_rows[0].citations
        assert citation["target_id"] == page_version_id
        assert citation["citation_type"] == "raw_source"
        assert citation["snippet"] == "cited line"
        assert citation["location"] == {"line": 1}
        notices = session.scalars(
            select(ReviewItem).where(ReviewItem.review_type == "source_deleted_notice")
        ).all()
        assert len(notices) == 1
        assert notices[0].status == "approved"


@pytest.mark.usefixtures("cached_converter_health")
def test_read_api_uploads_library_item(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)

    uploaded = client.post(
        f"/api/v1/workspaces/{workspace_id}/library/items",
        files={"file": ("notes.md", b"# Notes\n\nEvidence", "text/markdown")},
    )

    assert uploaded.status_code == 201
    source = uploaded.json()["data"]

    tree = client.get(f"/api/v1/workspaces/{workspace_id}/tree?section=library")
    assert tree.status_code == 200
    assert any(
        node["target_kind"] == "library_item" and node["target_id"] == source["id"]
        for node in tree.json()["data"]["nodes"]
    )

    reuploaded = client.post(
        f"/api/v1/workspaces/{workspace_id}/library/items",
        files={"file": ("notes.md", b"# Notes\n\nRevised", "text/markdown")},
    )

    assert reuploaded.status_code == 201, reuploaded.text
    assert reuploaded.json()["data"]["id"] != source["id"]

    new_version = client.post(
        f"/api/v1/workspaces/{workspace_id}/library/items/{source['id']}/versions",
        files={
            "file": ("notes.md", b"# Notes\n\nExplicit new version", "text/markdown")
        },
    )

    assert new_version.status_code == 201, new_version.text
    assert new_version.json()["data"]["id"] == source["id"]
    assert (
        new_version.json()["data"]["current_version"]["id"]
        != source["current_version"]["id"]
    )

    folder = client.post(
        f"/api/v1/workspaces/{workspace_id}/tree/nodes",
        json={"section": "library", "title": "Sources", "node_kind": "folder"},
    )
    assert folder.status_code in (200, 201), folder.text
    folder_id = folder.json()["data"]["id"]
    placed = client.post(
        f"/api/v1/workspaces/{workspace_id}/library/items",
        files={"file": ("placed.md", b"# Placed\n\nBody", "text/markdown")},
        data={"parent_node_id": folder_id},
    )
    assert placed.status_code == 201, placed.text
    placed_id = placed.json()["data"]["id"]
    nodes = client.get(
        f"/api/v1/workspaces/{workspace_id}/tree?section=library"
    ).json()["data"]["nodes"]
    item_node = next(
        node
        for node in nodes
        if node["target_kind"] == "library_item" and node["target_id"] == placed_id
    )
    assert item_node["parent_id"] == folder_id


def test_source_endpoints_reject_cross_workspace_identifier_pair(
    page_service, media_installer_factory
):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    foreign = client.post(
        "/api/v1/workspaces",
        json={"title": "Foreign", "slug": "foreign"},
    ).json()["data"]
    item_id, version_id, artifact_id = _register_extracted_item(
        page_service, UUID(foreign["id"]), media_installer_factory
    )
    for path in (
        f"items/{item_id}",
        f"versions/{version_id}",
        f"artifacts/{artifact_id}",
    ):
        response = client.get(f"/api/v1/workspaces/{workspace_id}/library/{path}")
        assert response.status_code == 404
        assert response.json()["error_code"] == "not_found"


def test_read_api_restricted_library_reads_need_owner_role(
    page_service, media_installer_factory
):
    owner = make_client(page_service)
    workspace_id = _workspace_id(owner)
    item_id, version_id, artifact_id = _register_extracted_item(
        page_service,
        UUID(workspace_id),
        media_installer_factory,
        trust_level="restricted",
    )

    listing = owner.get(f"/api/v1/workspaces/{workspace_id}/library/items")
    assert listing.status_code == 200
    (item,) = (row for row in listing.json()["data"] if row["id"] == item_id)
    assert item["processing_status"] == "completed"
    detail = owner.get(f"/api/v1/workspaces/{workspace_id}/library/items/{item_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["trust_level"] == "restricted"
    for path in (f"versions/{version_id}", f"artifacts/{artifact_id}"):
        owner_read = owner.get(f"/api/v1/workspaces/{workspace_id}/library/{path}")
        assert owner_read.status_code == 200, owner_read.text

    viewer = make_client(
        page_service, email="restricted-viewer@example.com", role="viewer"
    )
    listing = viewer.get(f"/api/v1/workspaces/{workspace_id}/library/items")
    assert listing.status_code == 200
    listing_body = listing.json()
    assert all(item["id"] != item_id for item in listing_body["data"])
    # The aggregate `total` must be permission-filtered so the count cannot
    # leak the existence of restricted items the viewer may not see.
    assert listing_body["total"] == 0
    assert listing_body["has_more"] is False

    restricted_listing = viewer.get(
        f"/api/v1/workspaces/{workspace_id}/library/items?trust=restricted"
    )
    assert restricted_listing.status_code == 200
    assert restricted_listing.json()["data"] == []
    assert restricted_listing.json()["total"] == 0

    for path in (
        f"items/{item_id}",
        f"versions/{version_id}",
        f"artifacts/{artifact_id}",
    ):
        denied = viewer.get(f"/api/v1/workspaces/{workspace_id}/library/{path}")
        assert denied.status_code == 403, denied.text
        assert denied.json()["error_code"] == "restricted_library_denied"

    upload = viewer.post(
        f"/api/v1/workspaces/{workspace_id}/library/items",
        files={"file": ("notes.md", b"# Notes", "text/markdown")},
    )
    assert upload.status_code == 403


def test_read_api_context_pages_paginate_with_cursor(page_service):
    client = make_client(page_service)
    workspace_id = _workspace_id(client)
    for index in range(2):
        _create_published_page(
            client, workspace_id, title=f"Page {index}", body_md=f"Body {index}"
        )

    first = client.get(f"/api/v1/workspaces/{workspace_id}/context/pages?limit=1")
    assert first.status_code == 200
    first_body = first.json()
    assert len(first_body["data"]) == 1
    assert first_body["total"] == 2
    assert first_body["has_more"] is True
    assert first_body["next_cursor"]

    second = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/pages"
        f"?limit=1&cursor={first_body['next_cursor']}"
    )
    assert second.status_code == 200
    second_body = second.json()
    assert len(second_body["data"]) == 1
    assert second_body["has_more"] is False
    assert second_body["next_cursor"] is None

    first_ids = {item["id"] for item in first_body["data"]}
    second_ids = {item["id"] for item in second_body["data"]}
    assert first_ids.isdisjoint(second_ids)


def test_activity_feed_splits_mcp_client_actor_into_ai_name_and_credential_owner(
    page_service,
):
    from backend.models.user import User

    owner = make_client(page_service)
    workspace_id = _workspace_id(owner)
    with page_service.session_factory.begin() as session:
        owner_user = session.scalar(
            select(User).where(User.email == "test@example.com")
        )
        owner_display_name = owner_user.display_name
        named_client = MCPClient(
            workspace_id=UUID(workspace_id),
            name="Claude Desktop",
            client_type="generic",
            issued_to_user_id=owner_user.id,
        )
        orphaned_client = MCPClient(
            workspace_id=UUID(workspace_id),
            name="Legacy Key",
            client_type="generic",
            issued_to_user_id=None,
        )
        session.add_all([named_client, orphaned_client])
        session.flush()
        for client in (named_client, orphaned_client):
            session.add(
                AuditEvent(
                    workspace_id=UUID(workspace_id),
                    actor_kind="mcp_client",
                    actor_id=str(client.id),
                    actor_type="mcp_client",
                    action="context_page.example_write",
                    target_kind="workspace",
                    target_id=UUID(workspace_id),
                )
            )

    activity = owner.get(f"/api/v1/workspaces/{workspace_id}/activity")
    assert activity.status_code == 200
    items = activity.json()["data"]["items"]
    actors_by_name = {
        item["actor"]["display_name"]: item["actor"]
        for item in items
        if item["actor"] is not None and item["actor"]["actor_kind"] == "mcp_client"
    }

    assert (
        actors_by_name["Claude Desktop"]["credential_owner_display_name"]
        == owner_display_name
    )
    assert actors_by_name["Legacy Key"]["credential_owner_display_name"] is None
