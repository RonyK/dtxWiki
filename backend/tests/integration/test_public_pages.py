"""T16 public publishing — unauthenticated read + publish gate (security)."""

from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.services.context.page_service import PagePublicExposureForbiddenError
from backend.services.context.public_page_exposure import (
    clear_public_page_exposure,
    grant_public_page_exposure,
)
from backend.services.read.index_refs import format_index_ref
from backend.services.workspace.tree_service import TreeService
from backend.tests.conftest import authenticate_test_client_in_workspace
from backend.tests.utils.context_git import save_then_publish

PUBLIC_FIELDS = {
    "references",
    "id",
    "slug",
    "title",
    "body_md",
    "updated_at",
    "exposure_scope",
    "link_targets",
    "diagrams",
}


def _authed_client(page_service) -> TestClient:
    client = _anon_client(page_service)
    workspace_id = authenticate_test_client_in_workspace(
        client, page_service.session_factory
    )
    with page_service.session_factory.begin() as session:
        session.get(Workspace, UUID(workspace_id)).visibility = "public"
    return client


def _anon_client(page_service, *, static_root=None) -> TestClient:
    # No authenticate_test_client → no session cookie → anonymous caller.
    return TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
            ),
            page_service=page_service,
            static_root=static_root,
        )
    )


def _make_page(page_service, slug: str, *, public: bool, published: bool = True):
    """Create a page; optionally give it a published head + is_public flag."""
    created = page_service.write_page(
        workspace_slug="default",
        slug=slug,
        title=slug.replace("-", " ").title(),
        body_md=f"# {slug}\n\nPublished body for {slug}.",
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
        as_draft=not published,
    )
    if not public:
        return created
    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, created.id)
        workspace = session.get(Workspace, page.workspace_id)
        workspace.visibility = "public"
        grant_public_page_exposure(
            page,
            scope="indexed_web",
            version_id=created.version_id,
        )
    return created


# --------------------------------------------------------------------------
# Public read (UNAUTHENTICATED).
# --------------------------------------------------------------------------


def test_public_read_returns_published_head_without_auth(page_service):
    created = _make_page(page_service, "public-intro", public=True)
    # Budget exception: these anonymous-exposure states require real published
    # exposure pointers and the REST payload; helper-only tests cannot prove
    # that a public URL is emitted without a private target or metadata leak.
    # Revocation below must recheck that exposure against the persisted pin.
    public_target = _make_page(page_service, "public-link-target", public=True)
    private_target = _make_page(page_service, "private-link-target", public=False)
    public_href = f"/p/{created.workspace_id}/{public_target.id}#details"
    private_href = f"/p/{created.workspace_id}/{private_target.id}"
    created = save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug="public-intro",
        title="Public Intro",
        body_md=(
            "# public-intro\n\nPublished body for public-intro.\n\n"
            f"[Public]({public_href}) [Private]({private_href}) "
            f"[[public-link-target]]\n@cite{{{public_href}}} @cite{{{private_href}}}"
        ),
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
        base_version_id=created.version_id,
        base_content_hash=created.content_hash,
    )
    # Budget exception: exact refs in historical bodies bypass authored-save
    # normalization. These two logical inputs prove public Context exposure
    # and non-Context denial; private Context denial shares the exposure branch
    # of the canonical private_href input above.
    public_ref = format_index_ref("context", public_target.id)
    with page_service.session_factory.begin() as session:
        folder_id = session.scalar(
            select(WorkspaceTreeNode.id).where(
                WorkspaceTreeNode.workspace_id == created.workspace_id,
                WorkspaceTreeNode.section == "context",
                WorkspaceTreeNode.parent_id.is_(None),
            )
        )
        folder_ref = format_index_ref("folder", folder_id)
        stored = session.get(ContextPageVersion, created.version_id)
        stored.body_md += f"\n[Public ref]({public_ref}) [Folder ref]({folder_ref})\n"
        original_body, original_hash = stored.body_md, stored.content_hash
        # Reuse the same public/private targets for citation projection. The
        # public target's mutable row can track an unshared draft rename;
        # anonymous References must derive its title from the exposed version.
        session.get(ContextPage, public_target.id).title = "Private draft target title"
    anon = _anon_client(page_service)

    resp = anon.get("/api/v1/public/w/default/pages/public-intro")

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert set(data.keys()) == PUBLIC_FIELDS
    assert data["exposure_scope"] == "indexed_web"
    references = data["references"]
    assert references[0]["title"] == "public-link-target"
    assert references[0]["href"] == "/w/default/pages/public-link-target#details"
    assert references[1]["state"] == "unavailable"
    assert references[1]["title"] is None and references[1]["target_id"] is None
    # Indexed public Workspace pages remain discoverable.
    assert "X-Robots-Tag" not in resp.headers
    assert "Cache-Control" not in resp.headers

    targets = {entry["locator"]: entry for entry in data["link_targets"]}
    assert targets[public_href] == {
        "locator": public_href,
        "href": "/w/default/pages/public-link-target#details",
        "state": "ok",
        "target_page_id": None,
    }
    assert targets["[[public-link-target]]"]["href"] == (
        "/w/default/pages/public-link-target"
    )
    assert targets[private_href] == {
        "locator": private_href,
        "href": None,
        "state": "unavailable",
        "target_page_id": None,
    }
    assert targets[public_ref]["href"] == "/w/default/pages/public-link-target"
    assert targets[public_ref]["target_page_id"] is None
    assert targets[folder_ref] == {
        "locator": folder_ref,
        "href": None,
        "state": "unavailable",
        "target_page_id": None,
    }
    with page_service.session_factory() as session:
        stored = session.get(ContextPageVersion, created.version_id)
        assert (stored.body_md, stored.content_hash) == (original_body, original_hash)
    # Revocation is checked live, even though the source's pin remains valid.
    with page_service.session_factory.begin() as session:
        clear_public_page_exposure(session.get(ContextPage, public_target.id))
    revoked = anon.get("/api/v1/public/w/default/pages/public-intro").json()["data"]
    assert all(entry["state"] == "unavailable" for entry in revoked["link_targets"])
    assert all(entry["href"] is None for entry in revoked["link_targets"])


def test_tree_archive_revokes_public_exposure_and_unarchive_keeps_it_private(
    page_service,
):
    created = _make_page(page_service, "public-tree-archived", public=True)
    tree = TreeService()
    with page_service.session_factory.begin() as session:
        node = session.scalar(
            select(WorkspaceTreeNode).where(
                WorkspaceTreeNode.target_kind == "context_page",
                WorkspaceTreeNode.target_id == created.id,
                WorkspaceTreeNode.primary_placement.is_(True),
            )
        )
        tree.archive_node(
            session=session,
            workspace_id=created.workspace_id,
            node_id=node.id,
            actor_kind="human",
            actor_id="dev-local-user",
        )

    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        assert page.lifecycle_status == "archived"
        assert page.is_public is False
        assert page.public_exposure_scope is None
        assert page.public_exposed_version_id is None
        assert page.current_published_version_id == created.version_id

    anon = _anon_client(page_service)
    assert (
        anon.get("/api/v1/public/w/default/pages/public-tree-archived").status_code
        == 404
    )

    save_then_publish(
        page_service.write_page,
        workspace_slug="default",
        slug="public-tree-archived",
        title="Public Tree Archived",
        body_md="# Public Tree Archived\n\nRevived body.",
        actor_kind="human",
        actor_id="dev-local-user",
        base_version_id=created.version_id,
        base_content_hash=created.content_hash,
        actor_provenance="browser_session",
    )

    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        assert page.lifecycle_status == "published"
        assert page.is_public is False
    assert (
        anon.get("/api/v1/public/w/default/pages/public-tree-archived").status_code
        == 404
    )


def test_public_read_private_draft_only_and_missing_all_404_identically(page_service):
    _make_page(page_service, "private-page", public=False)
    _make_page(page_service, "draft-only-page", published=False, public=False)
    anon = _anon_client(page_service)

    private = anon.get("/api/v1/public/w/default/pages/private-page")
    draft_only = anon.get("/api/v1/public/w/default/pages/draft-only-page")
    missing = anon.get("/api/v1/public/w/default/pages/does-not-exist")
    missing_ws = anon.get("/api/v1/public/w/no-such-ws/pages/whatever")

    responses = (private, draft_only, missing, missing_ws)
    for resp in responses:
        assert resp.status_code == 404
        assert resp.json()["error_code"] == "not_found"
        for leak in ("private-page", "draft-only-page", "default", "Private Page"):
            assert leak not in resp.text
    assert len({resp.json()["message"] for resp in responses}) == 1


def test_public_read_ignores_client_version_param(page_service):
    # A client cannot coax a different (e.g. draft) version out of the public
    # endpoint — extra query params are ignored; it always serves the head.
    _make_page(page_service, "version-locked", public=True)
    anon = _anon_client(page_service)

    resp = anon.get(
        "/api/v1/public/w/default/pages/version-locked",
        params={"version_id": str(UUID(int=0)), "version": "draft"},
    )
    assert resp.status_code == 200
    assert "Published body for version-locked." in resp.json()["data"]["body_md"]


# --------------------------------------------------------------------------
# Publish / unpublish (authed, editor+).
# --------------------------------------------------------------------------


def test_publish_requires_editor_role(page_service):
    owner = _authed_client(page_service)
    created = _make_page(page_service, "gate-page", public=False)

    path = (
        f"/api/v1/workspaces/{created.workspace_id}/context/pages/{created.id}/publish"
    )
    for role, status in (("viewer", 403), ("editor", 200)):
        client = TestClient(owner.app)
        authenticate_test_client_in_workspace(
            client, page_service.session_factory, email=f"{role}@example.com", role=role
        )
        assert client.post(path, json={"is_public": True}).status_code == status
    # Now anonymously readable.
    anon = _anon_client(page_service)
    assert anon.get("/api/v1/public/w/default/pages/gate-page").status_code == 200


def test_publish_without_published_head_returns_version_validation(page_service):
    client = _authed_client(page_service)
    created = _make_page(page_service, "no-head-page", published=False, public=False)

    resp = client.post(
        f"/api/v1/workspaces/{created.workspace_id}/context/pages/{created.id}/publish",
        json={"is_public": True},
    )
    assert resp.status_code == 422
    assert resp.json()["error_code"] == "page_has_no_published_version"


def test_public_exposure_cutover_conflict_is_409_and_rolls_back(page_service):
    client = _authed_client(page_service)
    created = _make_page(page_service, "cutover-exposure", public=False)
    with page_service.session_factory.begin() as session:
        version = session.get(ContextPageVersion, created.version_id)
        version.body_md = (
            f"![legacy](/api/v1/uploads/{created.workspace_id}/{'a' * 64}.png)"
        )

    response = client.post(
        f"/api/v1/workspaces/{created.workspace_id}/context/pages/{created.id}/publish",
        json={"is_public": True},
    )

    assert response.status_code == 409
    assert response.json()["error_code"] == "legacy_media_cutover_conflict"
    with page_service.session_factory() as session:
        assert session.get(ContextPage, created.id).public_exposure_scope is None


def test_private_workspace_share_requires_acknowledgement_bound_to_version(
    page_service,
):
    client = _authed_client(page_service)
    created = _make_page(page_service, "private-unlisted-page", public=False)
    with page_service.session_factory.begin() as session:
        workspace = session.get(Workspace, created.workspace_id)
        workspace.visibility = "private"
    path = (
        f"/api/v1/workspaces/{created.workspace_id}/context/pages/{created.id}/publish"
    )

    missing_ack = client.post(
        path,
        json={
            "is_public": True,
            "expected_published_version_id": str(created.version_id),
        },
    )
    assert missing_ack.status_code == 422
    assert (
        missing_ack.json()["error_code"] == "public_exposure_acknowledgement_required"
    )

    stale = client.post(
        path,
        json={
            "is_public": True,
            "acknowledge_public_exposure": True,
            "expected_published_version_id": "00000000-0000-0000-0000-000000000001",
        },
    )
    assert stale.status_code == 409
    assert stale.json()["error_code"] == "public_share_version_changed"

    missing_version = client.post(
        path,
        json={
            "is_public": True,
            "acknowledge_public_exposure": True,
        },
    )
    assert missing_version.status_code == 409
    assert missing_version.json()["error_code"] == "public_share_version_changed"

    shared = client.post(
        path,
        json={
            "is_public": True,
            "acknowledge_public_exposure": True,
            "expected_published_version_id": str(created.version_id),
        },
    )
    assert shared.status_code == 200
    assert shared.json()["data"]["is_public"] is True

    anonymous = _anon_client(page_service)
    public_read = anonymous.get("/api/v1/public/w/default/pages/private-unlisted-page")
    assert public_read.status_code == 200
    assert public_read.json()["data"]["exposure_scope"] == "unlisted_web"
    assert public_read.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert public_read.headers["Cache-Control"] == "no-store"


def test_nonpublic_share_requires_owner_browser_provenance(page_service):
    created = _make_page(page_service, "private-owner-browser", public=False)
    with page_service.session_factory.begin() as session:
        workspace = session.get(Workspace, created.workspace_id)
        workspace.visibility = "private"

    for role, provenance in (
        ("editor", "browser_session"),
        ("owner", "oauth_access_token"),
    ):
        with pytest.raises(PagePublicExposureForbiddenError):
            page_service.set_page_public(
                created.id,
                True,
                actor_kind="human",
                actor_id="dev-local-user",
                actor_role=role,
                actor_provenance=provenance,
                acknowledge_public_exposure=True,
                expected_published_version_id=created.version_id,
            )


def test_unpublish_revokes_public_access(page_service):
    client = _authed_client(page_service)
    created = _make_page(page_service, "revoke-page", public=True)
    anon = _anon_client(page_service)
    assert anon.get("/api/v1/public/w/default/pages/revoke-page").status_code == 200

    unpublish = client.post(
        f"/api/v1/workspaces/{created.workspace_id}/context/pages/{created.id}/publish",
        json={"is_public": False},
    )
    assert unpublish.status_code == 200
    assert unpublish.json()["data"]["is_public"] is False
    with page_service.session_factory() as session:
        page = session.get(ContextPage, created.id)
        assert page.is_public is False
        assert page.public_exposure_scope is None
        assert page.public_exposed_version_id is None
    assert anon.get("/api/v1/public/w/default/pages/revoke-page").status_code == 404


def test_unlisted_grant_advances_only_when_a_new_version_is_published(page_service):
    client = _authed_client(page_service)
    created = _make_page(page_service, "unlisted-pinned", public=False)
    with page_service.session_factory.begin() as session:
        workspace = session.get(Workspace, created.workspace_id)
        workspace.visibility = "team"
    shared = client.post(
        f"/api/v1/workspaces/{created.workspace_id}/context/pages/{created.id}/publish",
        json={
            "is_public": True,
            "acknowledge_public_exposure": True,
            "expected_published_version_id": str(created.version_id),
        },
    )
    assert shared.status_code == 200, shared.text
    anonymous = _anon_client(page_service)
    path = "/api/v1/public/w/default/pages/unlisted-pinned"

    edit = page_service.begin_context_edit(
        page_id=created.id,
        workspace_id=created.workspace_id,
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
        from_version_id=created.version_id,
        idempotency_key="unlisted-begin",
    )
    saved = page_service.autosave_page(
        page_id=created.id,
        workspace_id=created.workspace_id,
        title="Unlisted Pinned",
        body_md="# Unlisted Pinned\n\nNewly published body.",
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
        base_version_id=edit.version_id,
        base_content_hash=edit.content_hash,
        session_version_id=edit.version_id,
        expected_editing_revision=edit.editing_revision,
        idempotency_key="unlisted-save",
    )
    # A draft version must neither revoke the link nor expose the draft body.
    before_publish = anonymous.get(path)
    assert before_publish.status_code == 200
    assert (
        "Published body for unlisted-pinned."
        in before_publish.json()["data"]["body_md"]
    )
    assert "Newly published body." not in before_publish.text

    page_service.publish_draft(
        page_id=created.id,
        version_id=saved.version_id,
        reason="Publish the next unlisted version",
        publish_despite_findings=False,
        actor_kind="human",
        actor_id="dev-local-user",
        actor_provenance="browser_session",
        expected_content_hash=saved.content_hash,
        expected_references_hash=saved.references_hash,
    )

    after_publish = anonymous.get(path)
    assert after_publish.status_code == 200
    assert "Newly published body." in after_publish.json()["data"]["body_md"]
    assert after_publish.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert after_publish.headers["Cache-Control"] == "no-store"


def test_public_read_fails_closed_for_visibility_or_version_mismatch(page_service):
    created = _make_page(page_service, "grant-mismatch", public=True)
    other = _make_page(page_service, "grant-mismatch-other", public=False)
    anonymous = _anon_client(page_service)
    path = "/api/v1/public/w/default/pages/grant-mismatch"
    assert anonymous.get(path).status_code == 200

    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, created.id)
        workspace = session.get(Workspace, page.workspace_id)
        workspace.visibility = "team"
    assert anonymous.get(path).status_code == 404

    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, created.id)
        workspace = session.get(Workspace, page.workspace_id)
        workspace.visibility = "public"
        page.public_exposed_version_id = other.version_id
    assert anonymous.get(path).status_code == 404


def test_public_read_strips_frontmatter_and_uses_published_timestamp(page_service):
    # Security review follow-ups: the public body must not leak the managed YAML
    # frontmatter (tags/aliases), and updated_at must reflect the PUBLISHED
    # version, not the page row (which private draft edits re-stamp).
    from datetime import UTC, datetime

    from backend.models.document_reference import ContextPublishedCitation

    created = _make_page(page_service, "fm-page", public=True)
    private = _make_page(page_service, "fm-private", public=False)
    token = f"@cite{{/p/{created.workspace_id}/{private.id}}}"
    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, created.id)
        version = session.get(ContextPageVersion, page.current_published_version_id)
        version.body_md = (
            "---\n"
            "title: Fm Page\n"
            "slug: fm-page\n"
            "type: overview\n"
            'tags: ["internal", "confidential"]\n'
            'aliases: ["secret-alias"]\n'
            "---\n\n"
            f"# Fm Page\n\nVisible public body. 😀 {token}\n"
        ).replace("\n", "\r\n")
        # Stored publication offsets refer to the full source. Anonymous reads
        # strip frontmatter and normalize newlines before the renderer binds a
        # redacted target back to this already-authored token.
        start = version.body_md.index(token)
        session.add(
            ContextPublishedCitation(
                workspace_id=created.workspace_id,
                source_version_id=version.id,
                target_kind="context_page",
                context_page_id=private.id,
                sort_order=0,
                inline_count=1,
                metadata_present=False,
                legacy_count=0,
                occurrences=[
                    {"href": token[6:-1], "start": start, "end": start + len(token)}
                ],
            )
        )
        # A published-version timestamp distinct from the (later) page row.
        version.created_at = datetime(2026, 1, 2, tzinfo=UTC)

    anon = _anon_client(page_service)
    resp = anon.get("/api/v1/public/w/default/pages/fm-page")

    assert resp.status_code == 200
    data = resp.json()["data"]
    body = data["body_md"]
    # The frontmatter block and its tags/aliases are stripped; body remains.
    assert "Visible public body." in body
    assert "---" not in body
    for leak in ("internal", "secret-alias"):
        assert leak not in body
    # updated_at is the published version's timestamp, not a page-row value.
    assert data["updated_at"].startswith("2026-01-02")
    reference = data["references"][0]
    assert reference["state"] == "unavailable"
    assert reference["target_id"] is None and reference["title"] is None
    occurrence = reference["occurrences"][0]
    assert occurrence["href"] is None
    assert body[occurrence["start"] : occurrence["end"]] == token


def test_public_read_title_from_published_body_not_draft_page_row(page_service):
    # P1: page.title tracks the (possibly unpublished) draft version, so the
    # public title must be derived from the PUBLISHED body's heading — a draft
    # rename must never leak through the public endpoint.
    from dataclasses import replace

    from backend.domain.document_reference import DocumentRef
    from backend.policy.auth import ActorContext
    from backend.services.citation.document_references import resolve_document_targets

    viewer = ActorContext(
        actor_kind="human",
        actor_id="00000000-0000-0000-0000-000000000011",
        workspace_role="viewer",
        role="viewer",
        token_kind="session",
        scopes=("read",),
    )
    author_id = "00000000-0000-0000-0000-000000000010"
    author = replace(viewer, actor_id=author_id, workspace_role="editor", role="editor")

    created = _make_page(page_service, "title-page", public=True)
    with page_service.session_factory.begin() as session:
        page = session.get(ContextPage, created.id)
        version = session.get(ContextPageVersion, page.current_published_version_id)
        version.body_md = "# Published Title\n\nPublished body."
        session.flush()
        reference = DocumentRef("context_page", page.id)
        visible_title = resolve_document_targets(
            session, page.workspace_id, [reference], viewer
        )[reference.key].title
        # A later draft rename mutates the page row but not the published head.
        page.title = "Secret Draft Title"

    opened = page_service.begin_context_edit(
        page_id=created.id,
        workspace_id=created.workspace_id,
        actor_kind="human",
        actor_id=author_id,
        actor_provenance="browser_session",
        idempotency_key="reference-title-open",
    )
    page_service.autosave_page(
        page_id=created.id,
        workspace_id=created.workspace_id,
        title="Private staged title",
        body_md="# Private body title\n\nUnpublished body.",
        actor_kind="human",
        actor_id=author_id,
        actor_provenance="browser_session",
        base_version_id=opened.version_id,
        base_content_hash=opened.content_hash,
        expected_editing_revision=opened.editing_revision,
        editing_version_id=opened.version_id,
        idempotency_key="reference-title-save",
    )
    with page_service.session_factory() as session:
        assert (
            resolve_document_targets(
                session, created.workspace_id, [reference], viewer
            )[reference.key].title
            == visible_title
        )
        assert (
            resolve_document_targets(
                session, created.workspace_id, [reference], author
            )[reference.key].title
            == visible_title
        )

    anon = _anon_client(page_service)
    resp = anon.get("/api/v1/public/w/default/pages/title-page")

    assert resp.status_code == 200
    assert resp.json()["data"]["title"] == "Published Title"
    assert "Secret Draft Title" not in resp.text


def test_public_spa_share_route_error_fails_closed(page_service, tmp_path):
    anon = _anon_client(page_service, static_root=tmp_path)
    resp = anon.get("/w/default/pages/whatever-slug")
    assert resp.status_code == 404
    assert resp.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert resp.headers["Cache-Control"] == "no-store"


def test_public_validation_error_carries_noindex_nostore(page_service):
    # A pattern-invalid slug fails Path validation BEFORE the handler runs, but
    # the noindex/no-store guarantee must still hold on that 422 (middleware).
    anon = _anon_client(page_service)
    resp = anon.get("/api/v1/public/w/default/pages/Bad_Slug")
    assert resp.status_code == 422
    assert resp.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert resp.headers["Cache-Control"] == "no-store"
    # The unauthenticated route bounds path length (max_length=64) like the
    # authenticated sibling, so a huge slug is rejected before any DB lookup.
    overlong = anon.get("/api/v1/public/w/default/pages/" + ("a" * 100))
    assert overlong.status_code == 422
