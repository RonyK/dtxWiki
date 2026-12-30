"""Cross-consumer regression tests for canonical Library projections."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.models.bundle import AgentInputBundleItem
from backend.models.context import (
    ContextCitation,
    ContextPage,
    ContextPageVersion,
    EdgeProjection,
)
from backend.models.delegated_task import ClientDelegatedTask
from backend.models.job import Job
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
from backend.models.media import (
    BlobIncarnationRow,
    StoredBlobRow,
    WorkspaceMediaWriteIntent,
)
from backend.models.tree import WorkspaceTreeNode
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.schemas.context_write import CitationInput
from backend.schemas.graph import (
    GraphCitationEvidenceRequest,
    GraphQueryRequest,
    GraphSeed,
    GraphTimeQuery,
)
from backend.services.agent.bundle_service import AgentInputBundleService
from backend.services.agent.coverage_service import coverage_candidate_visible
from backend.services.agent.maintenance_rounds import TASK_BUILDERS
from backend.services.citation.evidence import CitationEvidenceService
from backend.services.context.write_service import ContextWriteService
from backend.services.graph.observation_service import GraphObservationService
from backend.services.graph.query_service import GraphQueryService, graph_node_id
from backend.services.graph.service import GraphService
from backend.services.library.service import LibraryService
from backend.services.read.actor_visible_read import library_item_visible
from backend.services.read.domain_read import DomainReadService
from backend.services.read_errors import ReadNotFoundError, ReadValidationError
from backend.services.workspace.tree_projection import TreeProjectionService
from backend.services.workspace.tree_service import _revived_library_lifecycle
from backend.tests.conftest import authenticate_test_client_in_workspace

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class _CanonicalFixture:
    item: LibraryItem
    ready_version: LibraryItemVersion
    pending_version: LibraryItemVersion
    selected_artifact: LibraryArtifact
    unselected_artifact: LibraryArtifact


def _workspace_id(session) -> UUID:
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _actor(workspace_id: UUID) -> ActorContext:
    return ActorContext(
        actor_kind="human",
        actor_id=str(uuid4()),
        token_kind="session",
        scopes=("read",),
        workspace_id=workspace_id,
        workspace_role="viewer",
        role="viewer",
    )


def _seed_library_blob(session, workspace_id: UUID, *, salt: str) -> tuple[UUID, int]:
    """Minimal blob/incarnation plumbing a LibraryArtifact row's FKs require."""

    now = datetime.now(UTC)
    if session.get(WorkspaceMediaWriteIntent, workspace_id) is None:
        session.add(
            WorkspaceMediaWriteIntent(
                workspace_id=workspace_id,
                state="open",
                delete_generation=0,
                updated_at=now,
            )
        )
        session.flush()
    blob_id = uuid4()
    session.add(
        StoredBlobRow(
            workspace_id=workspace_id, id=blob_id, sha256=salt * 64, next_epoch=2
        )
    )
    session.flush()
    session.add(
        BlobIncarnationRow(
            workspace_id=workspace_id,
            blob_id=blob_id,
            blob_epoch=1,
            byte_size=1,
            storage_key=f"w/{workspace_id.hex}/{salt}/{blob_id.hex}",
            state="available",
            publish_generation=1,
            security_generation=0,
            gc_generation=0,
            available_at=now,
        )
    )
    session.flush()
    return blob_id, 1


def _attempt(
    *,
    run: LibraryRun,
    version: LibraryItemVersion,
    chain_index: int,
    converter_id: str,
) -> LibraryAttempt:
    attempt = LibraryAttempt(
        workspace_id=version.workspace_id,
        run_id=run.id,
        library_item_version_id=version.id,
        stage="conversion",
        provider_id=converter_id,
        provider_version="1.0.0",
        provider_spi_version="1.0",
        config_hash="c" * 64,
        input_sha256="a" * 64,
        output_schema_version="1.0",
        status="completed",
        chain_index=chain_index,
        transport_retry_count=0,
        execution_generation=1,
    )
    attempt.conversion_detail = LibraryAttemptConversionDetail(
        manual_retry_disposition=None,
        disposition_reason=None,
    )
    return attempt


def _artifact(
    session,
    *,
    version: LibraryItemVersion,
    attempt: LibraryAttempt,
    text: str,
    digest_char: str,
) -> LibraryArtifact:
    blob_id, blob_epoch = _seed_library_blob(
        session, version.workspace_id, salt=digest_char
    )
    artifact = LibraryArtifact(
        workspace_id=version.workspace_id,
        library_item_version_id=version.id,
        attempt_id=attempt.id,
        stage="conversion",
        blob_workspace_id=version.workspace_id,
        blob_id=blob_id,
        blob_epoch=blob_epoch,
        role="markdown",
        kind="markdown",
        media_type="text/markdown",
        content_sha256=digest_char * 64,
        byte_size=len(text.encode()),
        ordinal=0,
    )
    artifact.conversion_detail = LibraryArtifactConversionDetail(
        sanitizer_version="test-v1",
        index_text=text,
        location_model={},
        is_complete=True,
    )
    return artifact


def _seed_canonical_fixture(session, workspace_id: UUID) -> _CanonicalFixture:
    item = LibraryItem(
        workspace_id=workspace_id,
        connector_type="upload",
        format_hint="pdf",
        uri=f"upload://canonical-{uuid4()}.pdf",
        title="Canonical Runbook",
        trust_level="trusted",
        lifecycle_status="ready",
    )
    session.add(item)
    session.flush()
    ready = LibraryItemVersion(
        workspace_id=workspace_id,
        library_item_id=item.id,
        version_no=1,
        content_hash="1" * 64,
        raw_storage_ref="inline://ready-source",
        processing_status="ready",
    )
    pending = LibraryItemVersion(
        workspace_id=workspace_id,
        library_item_id=item.id,
        version_no=2,
        content_hash="2" * 64,
        raw_storage_ref="inline://pending-source",
        processing_status="converting",
        previous_version_id=ready.id,
    )
    session.add_all([ready, pending])
    session.flush()
    item.current_ready_version_id = ready.id
    item.current_version_id = pending.id

    run = LibraryRun(
        workspace_id=workspace_id,
        library_item_version_id=ready.id,
        stage="conversion",
        run_seq=1,
        reason="initial",
        status="completed",
        provider_chain_json=[],
        policy_revision="test-v1",
        output_schema_version="1.0",
        idempotency_key=f"canonical:{ready.id}",
    )
    run.conversion_detail = LibraryRunConversionDetail(
        error_fallback_matrix_json={},
        per_provider_budget_json={},
        total_budget_json={},
    )
    session.add(run)
    session.flush()
    selected = _attempt(
        run=run,
        version=ready,
        chain_index=0,
        converter_id="selected",
    )
    stale = _attempt(
        run=run,
        version=ready,
        chain_index=1,
        converter_id="stale",
    )
    session.add_all([selected, stale])
    session.flush()
    ready.selected_conversion_attempt_id = selected.id
    selected_artifact = _artifact(
        session,
        version=ready,
        attempt=selected,
        text="# Selected\n\nSafe canonical body.",
        digest_char="3",
    )
    unselected_artifact = _artifact(
        session,
        version=ready,
        attempt=stale,
        text="# Stale\n\nMust not surface.",
        digest_char="4",
    )
    session.add_all([selected_artifact, unselected_artifact])
    session.flush()
    return _CanonicalFixture(
        item=item,
        ready_version=ready,
        pending_version=pending,
        selected_artifact=selected_artifact,
        unselected_artifact=unselected_artifact,
    )


def _seed_graph_page(session, workspace_id: UUID) -> ContextPage:
    page = ContextPage(
        workspace_id=workspace_id,
        slug=f"canonical-graph-{uuid4()}",
        title="Canonical Graph Seed",
        page_type="concept",
        lifecycle_status="published",
    )
    session.add(page)
    session.flush()
    version = ContextPageVersion(
        workspace_id=workspace_id,
        page_id=page.id,
        version_no=1,
        body_md="# Canonical Graph Seed",
        content_hash="canonical-graph-seed",
        actor_type="human",
        created_by_actor_kind="human",
        created_by_actor_id="tester",
        version_status="published_snapshot",
    )
    session.add(version)
    session.flush()
    page.current_version_id = version.id
    page.current_published_version_id = version.id
    return page


def test_actor_and_bundle_keep_last_ready_and_reject_unselected_attempt(
    session_factory,
):
    service = AgentInputBundleService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        seeded = _seed_canonical_fixture(session, workspace_id)
        actor = _actor(workspace_id)

        assert not library_item_visible(
            seeded.item,
            actor,
            workspace_id=workspace_id,
            version=seeded.pending_version,
        )
        candidates = service._library_artifact_ref_candidates(
            session,
            workspace_id,
            [seeded.selected_artifact.id],
            actor,
        )
        assert [candidate.pinned_id for candidate in candidates] == [
            seeded.selected_artifact.id
        ]
        with pytest.raises(ReadNotFoundError):
            service._library_artifact_ref_candidates(
                session,
                workspace_id,
                [seeded.unselected_artifact.id],
                actor,
            )

        selected_item = AgentInputBundleItem(
            bundle_id=uuid4(),
            source_kind="library_artifact_excerpt",
            library_artifact_id=seeded.selected_artifact.id,
            included_reason="test",
        )
        stale_item = AgentInputBundleItem(
            bundle_id=uuid4(),
            source_kind="library_artifact_excerpt",
            library_artifact_id=seeded.unselected_artifact.id,
            included_reason="test",
        )
        assert not service._bundle_item_visible(session, stale_item, None, workspace_id)
        # ``actor=None`` remains the internal full-visibility compatibility
        # path; canonicality still applies, but it must not introduce a new
        # trust-level authorization gate.
        seeded.item.trust_level = "restricted"
        assert service._bundle_item_visible(session, selected_item, None, workspace_id)


def test_rest_detail_and_direct_artifact_route_hide_unselected_attempt(
    page_service,
):
    client = TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
            ),
            page_service=page_service,
        )
    )
    workspace_id = UUID(
        authenticate_test_client_in_workspace(
            client,
            page_service.session_factory,
            email="canonical-rest-reader@example.com",
            workspace_slug="default",
        )
    )
    with page_service.session_factory.begin() as session:
        seeded = _seed_canonical_fixture(session, workspace_id)
        item_id = seeded.item.id
        selected_artifact_id = seeded.selected_artifact.id
        unselected_artifact_id = seeded.unselected_artifact.id

    detail = client.get(f"/api/v1/workspaces/{workspace_id}/library/items/{item_id}")
    selected = client.get(
        f"/api/v1/workspaces/{workspace_id}/library/artifacts/{selected_artifact_id}"
    )
    unselected = client.get(
        f"/api/v1/workspaces/{workspace_id}/library/artifacts/{unselected_artifact_id}"
    )
    client.close()

    assert detail.status_code == 200, detail.text
    assert [artifact["id"] for artifact in detail.json()["data"]["artifacts"]] == [
        str(selected_artifact_id)
    ]
    assert "Must not surface" not in detail.text
    assert selected.status_code == 200, selected.text
    assert unselected.status_code == 404, unselected.text
    assert unselected.json()["error_code"] == "not_found"


def test_graph_hydrates_only_ready_version_and_selected_attempt(
    session_factory, page_service
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        seeded = _seed_canonical_fixture(session, workspace_id)
        page = _seed_graph_page(session, workspace_id)
        targets = (
            ("library_artifact", seeded.selected_artifact.id),
            ("library_artifact", seeded.unselected_artifact.id),
            ("library_item_version", seeded.ready_version.id),
            ("library_item_version", seeded.pending_version.id),
        )
        for target_kind, target_id in targets:
            session.add(
                EdgeProjection(
                    workspace_id=workspace_id,
                    source_kind="context_page",
                    source_id=page.id,
                    target_kind=target_kind,
                    target_id=target_id,
                    edge_kind="citation_source",
                    provenance="curated",
                    weight=1.0,
                    source_ref={},
                )
            )
        page_id = page.id
        # The normalized document endpoint retains exact old evidence only in
        # an on-demand inspector. Reuse this selected/unselected lineage to
        # prove pagination and ACL without adding a separate DB lifecycle.
        raw = ContextCitation(
            id=UUID(int=401),
            workspace_id=workspace_id,
            target_kind="context_page_version",
            target_id=page.current_published_version_id,
            citation_type="raw_source",
            library_item_version_id=seeded.ready_version.id,
            snippet="Original raw evidence",
            location={"page": 2},
            verification_status="weak",
        )
        derived = ContextCitation(
            id=UUID(int=402),
            workspace_id=workspace_id,
            target_kind="context_page_version",
            target_id=page.current_published_version_id,
            citation_type="derived_artifact",
            library_artifact_id=seeded.selected_artifact.id,
            snippet="Selected artifact evidence",
            location={"section": "Evidence"},
            verification_status="strong",
        )
        hidden = ContextCitation(
            id=UUID(int=403),
            workspace_id=workspace_id,
            target_kind="context_page_version",
            target_id=page.current_published_version_id,
            citation_type="derived_artifact",
            library_artifact_id=seeded.unselected_artifact.id,
            snippet="Unselected evidence must stay private",
        )
        session.add_all([raw, derived, hidden])
        observed_at = datetime(2025, 8, 4, tzinfo=UTC)
        for target_kind, target_id in (
            ("library_item_version", seeded.ready_version.id),
            ("library_artifact", seeded.selected_artifact.id),
        ):
            GraphObservationService().record(
                session,
                workspace_id,
                operation="edge_created",
                source_kind="context_page",
                source_id=page_id,
                target_kind=target_kind,
                target_id=target_id,
                edge_kind="citation_source",
                occurred_at=observed_at,
                idempotency_key=f"legacy-history-{target_kind}",
                weight_delta=1.0,
            )

    with session_factory() as session:
        period_scene = GraphQueryService().query(
            session,
            workspace_id,
            request=GraphQueryRequest(
                seeds=[GraphSeed(kind="context_page", id=page_id)],
                layers=["evidence"],
                edge_kinds=["citation_source"],
                time=GraphTimeQuery(mode="current", from_=observed_at, to=observed_at),
            ),
            actor=_actor(workspace_id),
            usage_signals_enabled=False,
        )
        assert [(edge.edge_kind, edge.target) for edge in period_scene.edges] == [
            ("citation_source", graph_node_id("library_item", seeded.item.id)),
        ]
        assert period_scene.edges[0].weight == 2.0
        neighbors = GraphService().neighbors(
            session,
            workspace_id,
            kind="context_page",
            entity_id=page_id,
            actor=_actor(workspace_id),
            edge_kinds=("citation_source",),
            direction="out",
            limit=10,
        )

    visible = {(entry.kind, entry.id) for entry in neighbors}
    assert visible == {("library_item", seeded.item.id)}
    # Only the ready version and its selected artifact contribute. Pending
    # versions/unselected attempts must not raise the document's weight.
    assert len(neighbors) == 1 and neighbors[0].weight == 2.0
    # Exercise the same pair once through the real authenticated REST route;
    # service-only assertions cannot prove its composition and scope registry.
    with TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="inspector-test-secret",
            ),
            page_service=page_service,
        )
    ) as client:
        authenticate_test_client_in_workspace(
            client,
            page_service.session_factory,
            email="graph-inspector-reader@example.com",
            workspace_slug="default",
        )
        response = client.post(
            f"/api/v1/workspaces/{workspace_id}/graph/citations/evidence/query",
            json={
                "source_page_id": str(page_id),
                "target_kind": "library_item",
                "target_id": str(seeded.item.id),
            },
        )
        assert response.status_code == 200, response.text
        assert {row["id"] for row in response.json()["data"]["items"]} == {
            str(raw.id),
            str(derived.id),
        }
    reader = _actor(workspace_id)
    inspector = CitationEvidenceService(
        cursor_secret="legacy-inspector-test", read_service=DomainReadService()
    )
    request = GraphCitationEvidenceRequest(
        source_page_id=page_id,
        target_kind="library_item",
        target_id=seeded.item.id,
        limit=1,
    )
    with session_factory.begin() as session:
        first = inspector.query(
            session, workspace_id=workspace_id, request=request, actor=reader
        )
        assert (
            first.items[0].id == raw.id
            and first.items[0].library_item_version_id == seeded.ready_version.id
        )
        assert first.items[0].snippet == "Original raw evidence" and first.items[
            0
        ].location == {"page": 2}
        assert first.next_cursor is not None
        next_page = request.model_copy(update={"cursor": first.next_cursor})
        second = inspector.query(
            session, workspace_id=workspace_id, request=next_page, actor=reader
        )
        assert (
            second.items[0].id == derived.id
            and second.items[0].library_artifact_id == seeded.selected_artifact.id
        )
        assert (
            second.items[0].verification_status == "strong"
            and second.next_cursor is None
        )
        with pytest.raises(ReadValidationError):
            inspector.query(
                session,
                workspace_id=workspace_id,
                request=next_page,
                actor=_actor(workspace_id),
            )
        target = session.get(LibraryItem, seeded.item.id)
        target.trust_level = "restricted"
        session.flush()
        with pytest.raises(ReadNotFoundError):
            inspector.query(
                session, workspace_id=workspace_id, request=request, actor=reader
            )


def test_tree_projection_and_revival_use_selected_ready_artifacts(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        seeded = _seed_canonical_fixture(session, workspace_id)
        selected_node, stale_node = [
            WorkspaceTreeNode(
                id=uuid4(),
                workspace_id=workspace_id,
                target_kind="library_artifact",
                target_id=artifact.id,
            )
            for artifact in (seeded.selected_artifact, seeded.unselected_artifact)
        ]
        visible_ids = TreeProjectionService._visible_ids(
            session,
            [selected_node, stale_node],
            _actor(workspace_id),
        )
        assert selected_node.id in visible_ids
        assert stale_node.id not in visible_ids
        assert _revived_library_lifecycle(session, seeded.item) == "ready"


def test_maintenance_card_reads_selected_ready_markdown(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        seeded = _seed_canonical_fixture(session, workspace_id)
        ready_task = ClientDelegatedTask(
            id=uuid4(),
            workspace_id=workspace_id,
            task_type="import_batch_classify",
            target_kind="library_item",
            target_id=seeded.item.id,
            payload={"library_item_version_id": str(seeded.ready_version.id)},
        )

        builder = TASK_BUILDERS["import_batch_classify"]
        card = builder(session, ready_task)
        assert card is not None
        context = json.loads(card.untrusted_context.split("\n", 1)[1])
        assert context["text_excerpt"] == "# Selected\n\nSafe canonical body."


def test_residual_consumers_keep_ready_selected_content(session_factory):
    """An in-flight latest source must not replace the last ready view."""

    read_service = DomainReadService()
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        seeded = _seed_canonical_fixture(session, workspace_id)
        actor = _actor(workspace_id)

        selected_candidate = {
            "id": str(seeded.selected_artifact.id),
            "kind": "library_artifact",
        }
        stale_candidate = {
            "id": str(seeded.unselected_artifact.id),
            "kind": "library_artifact",
        }
        pending_candidate = {
            "id": str(seeded.pending_version.id),
            "kind": "library_item_version",
        }
        assert coverage_candidate_visible(
            session, selected_candidate, actor, workspace_id
        )
        assert not coverage_candidate_visible(
            session, stale_candidate, None, workspace_id
        )
        assert not coverage_candidate_visible(
            session, pending_candidate, actor, workspace_id
        )

        item_target = read_service.fetch_target(
            session,
            workspace_id,
            seeded.item.id,
            "library_item",
            actor=actor,
        )
        assert item_target["text"] == "# Selected\n\nSafe canonical body."
        assert item_target["metadata"]["version_id"] == str(seeded.ready_version.id)
        selected_target = read_service.fetch_target(
            session,
            workspace_id,
            seeded.selected_artifact.id,
            "library_artifact",
            actor=actor,
        )
        assert selected_target["text"] == "# Selected\n\nSafe canonical body."
        with pytest.raises(ReadNotFoundError):
            read_service.fetch_target(
                session,
                workspace_id,
                seeded.unselected_artifact.id,
                "library_artifact",
                actor=actor,
            )

        ContextWriteService._validate_citation_ref(
            session,
            workspace_id,
            CitationInput(
                citation_type="raw_source",
                library_item_version_id=seeded.ready_version.id,
            ),
        )
        ContextWriteService._validate_citation_ref(
            session,
            workspace_id,
            CitationInput(
                citation_type="derived_artifact",
                library_artifact_id=seeded.selected_artifact.id,
            ),
        )
        with pytest.raises(ReadNotFoundError):
            ContextWriteService._validate_citation_ref(
                session,
                workspace_id,
                CitationInput(
                    citation_type="raw_source",
                    library_item_version_id=seeded.pending_version.id,
                ),
            )
        with pytest.raises(ReadNotFoundError):
            ContextWriteService._validate_citation_ref(
                session,
                workspace_id,
                CitationInput(
                    citation_type="derived_artifact",
                    library_artifact_id=seeded.unselected_artifact.id,
                ),
            )


def test_context_citation_validation_is_opaque_across_workspaces(session_factory):
    with session_factory.begin() as session:
        requested_workspace_id = _workspace_id(session)
        foreign_workspace = Workspace(
            slug="foreign-context-citation",
            title="Foreign Context Citation",
            name="Foreign Context Citation",
        )
        session.add(foreign_workspace)
        session.flush()
        foreign = _seed_canonical_fixture(session, foreign_workspace.id)

        for citation_type, id_field, foreign_id in (
            ("raw_source", "library_item_version_id", foreign.ready_version.id),
            ("derived_artifact", "library_artifact_id", foreign.selected_artifact.id),
        ):
            with pytest.raises(ReadNotFoundError) as missing_error:
                ContextWriteService._validate_citation_ref(
                    session,
                    requested_workspace_id,
                    CitationInput(
                        citation_type=citation_type,
                        **{id_field: uuid4()},
                    ),
                )
            with pytest.raises(ReadNotFoundError) as foreign_error:
                ContextWriteService._validate_citation_ref(
                    session,
                    requested_workspace_id,
                    CitationInput(
                        citation_type=citation_type,
                        **{id_field: foreign_id},
                    ),
                )
            assert str(missing_error.value) == str(foreign_error.value)


def test_raw_text_citation_projects_legacy_inline_source_before_validation(
    session_factory, media_installer_factory
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace_id,
            canonical_uri=f"https://example.test/inline-citation-{uuid4()}",
            title="Inline citation compatibility",
            format_hint="markdown",
            raw_text="# Inline\n\nSafe legacy evidence.",
        )
        assert registration.library_item.current_ready_version_id is None
        assert registration.version.processing_status == "pending"

        ContextWriteService._validate_citation_ref(
            session,
            workspace_id,
            CitationInput(
                citation_type="raw_source",
                library_item_version_id=registration.version.id,
            ),
            media_installer_factory=media_installer_factory,
        )
        extraction_job = session.get(Job, registration.extraction_job.id)

        assert registration.library_item.current_ready_version_id == (
            registration.version.id
        )
        assert registration.version.processing_status == "completed"
        assert extraction_job is not None
        assert extraction_job.status == "completed"
