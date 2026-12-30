from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.models.agent import AgentPage
from backend.models.audit import AuditEvent
from backend.models.bundle import AgentInputBundle
from backend.models.library import LibraryItem
from backend.models.workspace import MCPClient, Workspace
from backend.policy.auth import ActorContext
from backend.schemas.agent import AgentPageDraftRequest, BuildBundleRequest
from backend.scripts.seed_dev import DEFAULT_AGENT_PAGE_SLUG
from backend.services.agent.bundle_service import AgentInputBundleService
from backend.services.agent.page_service import AgentPageService
from backend.services.library.extraction_service import ExtractionService
from backend.services.library.service import LibraryService
from backend.services.read_errors import ReadNotFoundError

ACTOR_ID = "00000000-0000-0000-0000-000000000010"


def _workspace_and_client(session):
    workspace = session.scalar(select(Workspace).where(Workspace.slug == "default"))
    client = session.scalar(
        select(MCPClient).where(MCPClient.workspace_id == workspace.id)
    )
    return workspace, client


def _owner_actor(workspace_id):
    return ActorContext(
        actor_kind="human",
        actor_id=ACTOR_ID,
        scopes=("*",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def _reader(workspace_id, role="editor"):
    return ActorContext(
        actor_kind="human",
        actor_id=ACTOR_ID,
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role=role,
        role=role,
    )


def _build(service, session, client_id, actor, **options):
    return service.build(
        session=session,
        workspace_id=actor.workspace_id,
        request=BuildBundleRequest(
            task_intent="maintain cited context",
            client_id=client_id,
            token_budget=2048,
            **options,
        ),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor=actor,
    )


def test_get_bundle_hides_hidden_items_from_lower_privileged_actor(session_factory):
    service = AgentInputBundleService()

    with session_factory.begin() as session:
        workspace, client = _workspace_and_client(session)
        agent_page = session.scalar(
            select(AgentPage).where(AgentPage.slug == DEFAULT_AGENT_PAGE_SLUG)
        )
        result = _build(service, session, client.id, _owner_actor(workspace.id))
        bundle = session.get(AgentInputBundle, result.bundle_id)
        audit = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "bundle.build")
        )
        workspace_id = workspace.id
        bundle_id = result.bundle_id

        owner_view = service.get_bundle(
            session, workspace_id, bundle_id, actor=_owner_actor(workspace_id)
        )
        editor_view = service.get_bundle(
            session, workspace_id, bundle_id, actor=_reader(workspace_id)
        )

    pin = agent_page.current_active_version_id
    assert result.items[0].pinned_id == pin
    assert result.items[0].omission_reason is None
    assert result.invalidation_keys["context_version_refs"] == []
    assert owner_view.status == "generated"
    assert bundle.ttl_seconds == 3600
    assert audit.target_id == bundle.id
    assert owner_view.items[0].pinned_id == pin
    assert pin not in {item.pinned_id for item in editor_view.items}


def test_get_bundle_hides_draft_agent_version_from_non_drafts_actor(session_factory):
    service = AgentInputBundleService()
    agent_service = AgentPageService()

    with session_factory.begin() as session:
        workspace, client = _workspace_and_client(session)
        wsid = workspace.id
        draft = agent_service.write_draft(
            session=session,
            workspace_id=wsid,
            request=AgentPageDraftRequest(
                category="skill",
                title="Draft Instruction",
                slug="draft-instruction",
                body_markdown="# Draft Instruction\n\nNot active.",
                reason="draft should not inject",
            ),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor_provenance="browser_session",
        )
        result = _build(
            service,
            session,
            client.id,
            _owner_actor(wsid),
            requested_categories=["skill"],
        )
        bundle_id = result.bundle_id

        editor_view = service.get_bundle(session, wsid, bundle_id, actor=_reader(wsid))
        viewer_view = service.get_bundle(
            session, wsid, bundle_id, actor=_reader(wsid, "viewer")
        )

    omitted_entry = next(
        item for item in result.items if item.omission_reason == "draft_not_injectable"
    )
    assert omitted_entry.pinned_id == draft.draft_version_id
    stored = next(
        item for item in editor_view.items if item.pinned_id == draft.draft_version_id
    )
    assert stored.omission_reason == "draft_not_injectable"
    assert stored.included_reason is None
    assert draft.draft_version_id not in {item.pinned_id for item in viewer_view.items}


def test_bundle_ids_are_workspace_scoped_and_opaque(session_factory):
    service = AgentInputBundleService()

    with session_factory.begin() as session:
        workspace, client = _workspace_and_client(session)
        owner = _owner_actor(workspace.id)
        result = _build(service, session, client.id, owner)
        foreign_workspace = Workspace(
            slug="foreign-bundle-scope",
            title="Foreign Bundle Scope",
            name="Foreign Bundle Scope",
        )
        session.add(foreign_workspace)
        session.flush()
        foreign_client = MCPClient(
            workspace_id=foreign_workspace.id,
            name="foreign-bundle-client",
            client_type="generic",
            scopes=["read"],
        )
        session.add(foreign_client)
        session.flush()

        foreign_owner = _owner_actor(foreign_workspace.id)
        with pytest.raises(ReadNotFoundError) as missing_bundle_error:
            service.get_bundle(session, foreign_workspace.id, uuid4(), foreign_owner)
        with pytest.raises(ReadNotFoundError) as foreign_bundle_error:
            service.get_bundle(
                session, foreign_workspace.id, result.bundle_id, actor=foreign_owner
            )
        with pytest.raises(ReadNotFoundError) as missing_client_error:
            _build(service, session, uuid4(), owner)
        with pytest.raises(ReadNotFoundError) as foreign_client_error:
            _build(service, session, foreign_client.id, owner)

    assert str(foreign_bundle_error.value) == str(missing_bundle_error.value)
    assert str(foreign_client_error.value) == str(missing_client_error.value)
    assert str(workspace.id) not in str(foreign_bundle_error.value)
    assert str(foreign_workspace.id) not in str(foreign_client_error.value)


def test_bundle_service_pins_context_and_library_artifact_refs(
    session_factory, page_service, media_installer_factory
):
    service = AgentInputBundleService()
    page = page_service.write_page(
        workspace_slug="default",
        slug="bundle-context",
        title="Bundle Context",
        body_md="# Bundle Context\n\nContext ref body",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )

    with session_factory.begin() as session:
        workspace, client = _workspace_and_client(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/bundle-source",
            title="Bundle Source",
            raw_text="# Bundle Source\n\nArtifact ref body",
        )
        artifact = ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        wsid = workspace.id
        owner = _owner_actor(wsid)
        result = _build(
            service,
            session,
            client.id,
            owner,
            context_refs=[page.version_id],
            library_artifact_refs=[artifact.id],
        )
        before = service.get_bundle(session, wsid, result.bundle_id, actor=owner)
        pins = {item.pinned_id for item in before.items}
        assert page.version_id in pins
        assert artifact.id in pins

        item = session.get(LibraryItem, registration.version.library_item_id)
        item.lifecycle_status = "archived"
        session.flush()
        after = service.get_bundle(session, wsid, result.bundle_id, actor=owner)
        assert artifact.id not in {item.pinned_id for item in after.items}

    context_entry = next(
        item for item in result.items if item.source_kind == "context_page_excerpt"
    )
    artifact_entry = next(
        item for item in result.items if item.source_kind == "library_artifact_excerpt"
    )
    assert context_entry.included_reason == "requested_context_ref"
    assert artifact_entry.included_reason == "requested_library_artifact_ref"
    assert str(page.version_id) in result.invalidation_keys["context_version_refs"]
    assert str(artifact.id) in result.invalidation_keys["library_artifact_refs"]


def test_bundle_service_ignores_forged_role_and_rejects_restricted_artifact_refs(
    session_factory, media_installer_factory
):
    service = AgentInputBundleService()
    with session_factory.begin() as session:
        workspace, client = _workspace_and_client(session)
        sensitive_page = session.scalar(
            select(AgentPage).where(AgentPage.slug == DEFAULT_AGENT_PAGE_SLUG)
        )
        editor = _reader(workspace.id)
        result = _build(
            service,
            session,
            client.id,
            editor,
            requested_categories=["agent_guide"],
            permission_context={"role": "owner"},
        )
        assert sensitive_page.current_active_version_id not in {
            item.pinned_id for item in result.items
        }

        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/restricted-bundle-source",
            title="Restricted Bundle Source",
            raw_text="# Restricted\n\nPrivate bundle body.",
            trust_level="restricted",
        )
        artifact = ExtractionService(
            media_installer_factory=media_installer_factory
        ).extract_library_item_version(
            session=session,
            library_item_version_id=registration.version.id,
        )
        with pytest.raises(ReadNotFoundError):
            _build(
                service,
                session,
                client.id,
                editor,
                library_artifact_refs=[artifact.id],
                permission_context={"role": "owner"},
            )
