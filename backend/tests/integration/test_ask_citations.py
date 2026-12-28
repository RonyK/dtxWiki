"""H2 regression: Ask must cite the right ids regardless of retrieval mode.

Semantic/hybrid hits carry the *chunk* id in ``RankedResult.id`` and the stable
document id in ``source_ref`` (kind="content_chunk"), and use type
"library_item" (not "library_artifact"). Before the fix Ask stored chunk ids as
context-page ids and never matched the library type, so citations were wrong or
empty under the semantic/hybrid tier that Ask now prefers.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select

from backend.llm.binding import ModelBinding
from backend.models.ask import AskTurn, AskTurnCitation
from backend.models.chunk import ContentChunk
from backend.models.context import ContextPage, ContextPageVersion
from backend.models.coverage import KnowledgeCoverageGap
from backend.models.delegated_task import ClientDelegatedTask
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
from backend.schemas.ask import AskSessionCreate, AskTurnCreate
from backend.schemas.context_ingress import AskTurnPromoteRequest
from backend.schemas.read import RankedResult, SearchPayload
from backend.services.ask.service import AskService
from backend.services.ask.types import AskEvidence
from backend.services.ask.visibility import ask_evidence_visible
from backend.services.context_ingress_service import ContextIngressService
from backend.services.context_link_targets import ask_context_link_targets
from backend.services.graph.service import GraphService
from backend.services.read_errors import ReadNotFoundError
from backend.services.search_service import SearchService
from backend.services.workspace_urls import workspace_path
from backend.spi.llm import CanonicalTextResult, GenerationFeatures, TextMessage
from backend.tests.utils.ask import create_turn_in_session

pytestmark = pytest.mark.integration

ACTOR_ID = "00000000-0000-0000-0000-000000000010"


def _actor(role: str) -> ActorContext:
    return ActorContext(
        actor_kind="human",
        actor_id=ACTOR_ID,
        token_kind="session",
        workspace_role=role,
        role=role,
    )


class FakeSemanticSearch:
    """Returns semantic-shaped results: chunk id in ``id``, document id in
    ``source_ref``. ``context`` results answer the context_page scope; ``library``
    results answer the library_artifact fallback scope."""

    def __init__(self, context=None, library=None, warnings=None):
        self._context = context or []
        self._library = library or []
        self._warnings = warnings or []
        self.actors = []

    def supported_modes(self):
        return {"keyword", "semantic", "hybrid"}

    def search(self, **kwargs):
        self.actors.append(kwargs.get("actor"))
        scope = kwargs["scope"]
        results = (
            self._context
            if scope == "context_page"
            else (self._library if scope == "library_artifact" else [])
        )
        return SearchPayload(
            ranked_results=results,
            supported_retrieval_modes=["keyword", "semantic", "hybrid"],
            permission_note=None,
            next_cursor=None,
            warnings=self._warnings,
        )


class _RecordingPort:
    features = GenerationFeatures(streaming=False, steering=False)

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[TextMessage, ...]] = []

    async def generate(self, request, _context):
        self.calls.append(request.messages)
        return CanonicalTextResult(text=self.answers.pop(0), termination="completed")


def _ws(session) -> Workspace:
    return session.scalar(select(Workspace).where(Workspace.slug == "default"))


def _seed_page(session, workspace_id) -> ContextPage:
    page = ContextPage(
        id=uuid4(),
        workspace_id=workspace_id,
        slug="dep-plan",
        title="Deployment Plan",
        aliases=[],
        tags=[],
    )
    session.add(page)
    session.flush()
    return page


def _seed_library(session, workspace_id):
    item = LibraryItem(
        workspace_id=workspace_id,
        connector_type="upload",
        uri="upload://doc.md",
        title="Doc",
    )
    session.add(item)
    session.flush()
    version = LibraryItemVersion(
        workspace_id=workspace_id,
        library_item_id=item.id,
        version_no=1,
        content_hash="h1",
        raw_storage_ref="inline://raw",
        processing_status="completed",
    )
    session.add(version)
    session.flush()
    item.current_version_id = version.id
    item.current_ready_version_id = version.id
    # session_factory (backend/tests/conftest.py) uses a bare create_engine()
    # with no PRAGMA foreign_keys=ON, so run_id/attempt_id/blob_id need not
    # reference other real rows -- only the NOT NULL/CHECK-satisfying columns
    # and the selected_conversion_attempt_id link (required by
    # canonical_library_artifact_belongs_to_item now that A-1 retired the
    # nullable-attempt "belongs by default" shape) matter for this test.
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
    attempt = LibraryAttempt(
        workspace_id=workspace_id,
        run_id=run.id,
        library_item_version_id=version.id,
        stage="conversion",
        provider_id="test.provider",
        provider_version="1",
        provider_spi_version="1",
        config_hash="test",
        input_sha256="0" * 64,
        output_schema_version="1",
        status="completed",
        chain_index=0,
    )
    attempt.conversion_detail = LibraryAttemptConversionDetail(
        manual_retry_disposition=None,
        disposition_reason=None,
    )
    session.add(attempt)
    session.flush()
    artifact = LibraryArtifact(
        workspace_id=workspace_id,
        library_item_version_id=version.id,
        attempt_id=attempt.id,
        stage="conversion",
        blob_workspace_id=workspace_id,
        blob_id=uuid4(),
        blob_epoch=1,
        role="markdown",
        kind="text",
        media_type="text/plain",
        content_sha256="a" * 64,
        byte_size=len("Body"),
    )
    artifact.conversion_detail = LibraryArtifactConversionDetail(
        is_complete=True,
        index_text="Body",
    )
    session.add(artifact)
    session.flush()
    version.selected_conversion_attempt_id = attempt.id
    session.add(version)
    session.flush()
    return item, artifact


def _semantic_context_result(
    page_id: UUID, version_id: UUID | None = None
) -> RankedResult:
    return RankedResult(
        id=uuid4(),  # chunk id — deliberately NOT the page id
        type="context_page",
        title="Deployment Plan",
        snippet="Rollout guidance",
        score=1.0,
        citation_available=True,
        # The version the chunk was cut from; Ask cites only such hits.
        version_id=version_id or uuid4(),
        source_ref={"kind": "content_chunk", "document_id": str(page_id)},
    )


def _semantic_library_result(item_id: UUID) -> RankedResult:
    return RankedResult(
        id=uuid4(),  # chunk id
        type="library_item",  # semantic emits library_item, not library_artifact
        title="Doc",
        snippet="Body",
        score=1.0,
        citation_available=True,
        source_ref={"kind": "content_chunk", "document_id": str(item_id)},
    )


def _cited_visible(session, page_ids, artifact_ids, actor, workspace_id) -> bool:
    return ask_evidence_visible(
        session,
        context_refs=[(page_id, None) for page_id in page_ids],
        artifact_ids=artifact_ids,
        actor=actor,
        workspace_id=workspace_id,
    )


def _create_turn(
    service,
    session,
    workspace_id,
    message,
    *,
    expected_warnings=None,
    actor=None,
):
    ask_session = service.sessions.create_session(
        session=session,
        workspace_id=workspace_id,
        request=AskSessionCreate(),
        actor_kind="human",
        actor_id=ACTOR_ID,
    )
    detail, warnings = create_turn_in_session(
        service,
        session=session,
        workspace_id=workspace_id,
        ask_session_id=ask_session.id,
        request=AskTurnCreate(user_message=message),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor=actor,
    )
    assert warnings == (expected_warnings or [])
    turn = session.scalar(
        select(AskTurn).where(AskTurn.ask_session_id == ask_session.id)
    )
    return turn, detail


def test_proposal_evidence_visible_rejects_cross_workspace_turn(session_factory):
    # Codex final: a proposal and its source turn have independent workspace
    # ancestry. A malformed workspace-A proposal referencing a workspace-B turn
    # (whose citations may be empty/visible) must fail closed, not launder B's
    # cloned answer to an A-only actor.
    from uuid import uuid4

    from backend.services.context_ingress_service import _proposal_evidence_visible

    with session_factory.begin() as session:
        workspace = _ws(session)
        service = AskService(search_service=FakeSemanticSearch())
        turn, _ = _create_turn(
            service,
            session,
            workspace.id,
            "cross-workspace check",
            expected_warnings=["coverage_gap_recorded"],
        )
        owner = _actor("owner")

        # Correct proposal workspace: the (uncited) turn is visible.
        assert _proposal_evidence_visible(session, turn.id, owner, workspace.id) is True
        # A foreign proposal workspace must fail closed on the mismatch.
        assert _proposal_evidence_visible(session, turn.id, owner, uuid4()) is False


def test_ask_passes_actor_to_every_search_lane(session_factory):
    search = FakeSemanticSearch()
    actor = _actor("viewer")
    with session_factory.begin() as session:
        workspace = _ws(session)
        service = AskService(search_service=search)
        _create_turn(
            service,
            session,
            workspace.id,
            "actor visibility check",
            expected_warnings=["coverage_gap_recorded"],
            actor=actor,
        )

    assert search.actors
    assert all(observed is actor for observed in search.actors)


def test_ask_cites_page_id_for_semantic_chunk_result(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        page = _seed_page(session, workspace.id)
        published_version = ContextPageVersion(
            workspace_id=workspace.id,
            page_id=page.id,
            version_no=1,
            body_md="Rollout guidance",
            content_hash="ask-published",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="published_snapshot",
        )
        session.add(published_version)
        session.flush()
        draft_version = ContextPageVersion(
            workspace_id=workspace.id,
            page_id=page.id,
            parent_version_id=published_version.id,
            version_no=2,
            body_md="Unpublished draft evidence must not be cited",
            content_hash="ask-draft",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="draft",
        )
        session.add(draft_version)
        session.flush()
        page.current_published_version_id = published_version.id
        page.current_version_id = published_version.id
        page.latest_draft_version_id = draft_version.id
        session.flush()
        published = _semantic_context_result(page.id).model_copy(
            update={
                "version_id": published_version.id,
                "version_status": "published_snapshot",
            }
        )
        draft = published.model_copy(
            update={
                "id": uuid4(),
                "version_id": draft_version.id,
                "version_status": "draft",
                "citation_available": False,
                "snippet": draft_version.body_md,
                "score": 2.0,
            }
        )

        class SemanticRetriever:
            def supported_modes(self):
                return {"keyword", "semantic", "hybrid"}

            def retrieve(self, **kwargs):
                return [draft, published]

        class RecordingSearch(SearchService):
            def __init__(self):
                super().__init__(retrievers=[SemanticRetriever()])
                self.calls = []

            def search(self, **kwargs):
                self.calls.append((kwargs["scope"], kwargs.get("citable_only")))
                return super().search(**kwargs)

        search = RecordingSearch()
        service = AskService(search_service=search)
        turn, detail = _create_turn(
            service,
            session,
            workspace.id,
            "how do we roll out?",
            actor=_actor("owner"),
        )
        cited = session.scalars(
            select(AskTurnCitation.target_id)
            .where(AskTurnCitation.ask_turn_id == turn.id)
            .where(AskTurnCitation.target_kind == "context_page")
            .order_by(AskTurnCitation.rank)
        ).all()
    assert cited == [page.id]
    assert search.calls == [("context_page", True)]
    assert len(detail.retrieval_trace) == 1
    assert detail.retrieval_trace[0]["id"] == str(page.id)
    assert detail.retrieval_trace[0]["version_id"] == str(published.version_id)
    assert "Unpublished draft evidence" not in detail.assistant_message


def test_ask_links_share_queries_for_session_ancestors(session_factory):
    with session_factory.begin() as session:
        workspace_id = _ws(session).id
        service = AskService()
        links = []
        for title in ("First Ask session", "Second Ask session"):
            ask_session = service.sessions.create_session(
                session=session,
                workspace_id=workspace_id,
                request=AskSessionCreate(title=title),
                actor_kind="human",
                actor_id=ACTOR_ID,
                actor=_actor("owner"),
            )
            links.append(f"{workspace_path(workspace_id)}/ask/{ask_session.id}")
        body = "\n\n".join(f"[Session]({href})" for href in links)
        read_count = 0

        def count_reads(*_args):
            nonlocal read_count
            read_count += 1

        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", count_reads)
        try:
            targets = ask_context_link_targets(
                session, body=body, workspace_id=workspace_id, actor=_actor("viewer")
            )
        finally:
            event.remove(engine, "before_cursor_execute", count_reads)

    assert [target.href for target in targets] == links
    # A batch of links uses one session read and one read for their tree paths.
    assert read_count <= 2


def test_ask_session_read_redacts_evidence_for_actor_without_visibility(
    session_factory,
):
    # H-01: an answer grounded in a draft Context page (editor-visible only) must
    # be redacted when a viewer reads the session back, so the stored answer /
    # citations / trace cannot replay evidence the current actor cannot read.
    with session_factory.begin() as session:
        workspace = _ws(session)
        draft = ContextPage(
            workspace_id=workspace.id,
            slug="ask-h01-draft",
            title="H01 Draft Source",
            page_type="concept",
            lifecycle_status="draft",
        )
        session.add(draft)
        session.flush()
        version = ContextPageVersion(
            workspace_id=draft.workspace_id,
            page_id=draft.id,
            version_no=1,
            body_md="# H01 Draft Source\n\nDraft evidence body.",
            content_hash="ask-h01-draft-v1",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="draft",
        )
        session.add(version)
        session.flush()
        draft.current_version_id = version.id
        draft.latest_draft_version_id = version.id
        draft_id = draft.id
        public = _seed_page(session, workspace.id)
        published = ContextPageVersion(
            workspace_id=workspace.id,
            page_id=public.id,
            version_no=1,
            body_md=f"---\nnote: {'long ' * 400}\nstatus: deprecated\n---\nRollback",
            content_hash="ask-h01-public-v1",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="published_snapshot",
        )
        session.add(published)
        session.flush()
        public.current_published_version_id = published.id
        public.current_version_id = published.id

        search = FakeSemanticSearch(
            context=[_semantic_context_result(draft_id, version.id)]
        )
        port = _RecordingPort("The plan [1].", "Roll it back [1].")
        binding = ModelBinding(
            port=port,
            target={"kind": "server", "model": "test-default"},
            model="test-default",
            max_output_tokens=1024,
            context_window=None,
        )
        service = AskService(search_service=search)
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace.id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=_actor("editor"),
        )
        create_turn_in_session(
            service,
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(user_message="what is the plan?"),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=_actor("editor"),
            binding=binding,
        )
        search._context = [_semantic_context_result(public.id, published.id)]
        search_turn_id = service.store.submit_turn(
            session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(
                user_message="find rollback guidance", selection=None
            ),
            actor_kind="human",
            actor_id=ACTOR_ID,
        )
        actor = _actor("editor")
        prepared = service.retriever.prepare_turn(
            session,
            workspace.id,
            search_turn_id,
            actor,
            keyword_only=True,
        )
        service.store.finish_turn(
            session,
            workspace.id,
            prepared,
            service.composer.compose_evidence(prepared),
        )
        # The follow-up uses public evidence and the earlier model exchange.
        follow_up, _warnings = create_turn_in_session(
            service,
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(user_message="how do I roll it back?"),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=_actor("editor"),
            binding=binding,
        )
        # The model saw the earlier exchange and the follow-up with its pack.
        *history, question = port.calls[1]
        # Only the model is told what the author states, however long it is.
        assert "status: deprecated" in question.text
        assert "status" not in service.composer.compose_evidence(prepared).answer
        assert [(message.role, message.text) for message in history] == [
            ("user", "what is the plan?"),
            ("assistant", "The plan [1]."),
        ]
        # Saving it is refused where reading it is: at the promotion entry.
        ingress = ContextIngressService()
        with pytest.raises(ReadNotFoundError):
            ingress.promote_ask_turn(
                session=session,
                workspace_id=workspace.id,
                ask_turn_id=follow_up.id,
                request=AskTurnPromoteRequest(
                    save_mode="create_page", page_type="concept"
                ),
                actor_kind="human",
                actor_id=ACTOR_ID,
                actor=_actor("viewer"),
            )
        proposal = ingress.promote_ask_turn(
            session=session,
            workspace_id=workspace.id,
            ask_turn_id=follow_up.id,
            request=AskTurnPromoteRequest(
                save_mode="create_page",
                page_type="concept",
                alternatives=[{"body_markdown": "Draft rollback note"}],
            ),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=actor,
        )
        assert proposal.source_ref.id == follow_up.id
        assert proposal.proposed_title == follow_up.user_message
        assert proposal.placement_reason
        assert len(proposal.alternatives) == 2
        restricted = ingress.get_proposal(
            session, workspace.id, proposal.id, _actor("viewer")
        )
        assert restricted.id == proposal.id
        assert restricted.source_ref.id is None
        assert restricted.proposed_title == "Ask proposal"
        assert restricted.placement_reason is None
        assert restricted.alternatives == []
        editor_detail = service.reader.get_session(
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            actor=_actor("editor"),
        )
        viewer_detail = service.reader.get_session(
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            actor=_actor("viewer"),
        )

    assert follow_up.cited_context_page_ids == [public.id]
    # It cites only the public page but drew on the draft: whoever cannot read
    # the draft cannot read or save it.
    assert editor_detail.turns[2].assistant_message == "Roll it back [1]."
    assert viewer_detail.turns[2].assistant_message != "Roll it back [1]."
    assert viewer_detail.turns[2].cited_context_page_ids == []
    editor_turn = editor_detail.turns[0]
    viewer_turn = viewer_detail.turns[0]
    # The editor who can read the draft evidence sees the full answer.
    assert editor_turn.cited_context_page_ids == [draft_id]
    assert editor_turn.retrieval_trace
    # The viewer cannot read the draft, so the whole evidence-derived payload is
    # redacted.
    assert viewer_turn.cited_context_page_ids == []
    assert viewer_turn.cited_library_artifact_ids == []
    assert viewer_turn.retrieval_trace == []
    assert viewer_turn.assistant_message != editor_turn.assistant_message
    assert "access" in viewer_turn.assistant_message.lower()


def test_ask_history_resumes_after_turns_with_the_same_execution_time(session_factory):
    service = AskService(search_service=FakeSemanticSearch())
    actor = _actor("editor")
    with session_factory.begin() as session:
        workspace = _ws(session)
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace.id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=actor,
        )
        # Search-only turns fill a page. The model answer at its edge and the
        # older one share a timestamp, so the cursor must also use turn_no.
        started_at = datetime.now(UTC)
        evidence = AskEvidence()
        answers = {1: "Older answer", 3: "Answer at the boundary", 22: "Latest answer"}
        session.add_all(
            AskTurn(
                workspace_id=workspace.id,
                ask_session_id=ask_session.id,
                turn_no=turn_no,
                started_at=started_at,
                user_message=f"Question {turn_no}",
                assistant_message=answers.get(turn_no, "Search result"),
                input_evidence=evidence.to_record(),
                generation={
                    "outcome": "completed" if turn_no in answers else "evidence_pack"
                },
            )
            for turn_no in range(1, 23)
        )
        current = AskTurn(
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            turn_no=23,
            started_at=started_at,
            status="pending",
        )
        session.add(current)
        session.flush()

        history = service.retriever._history(session, workspace.id, current, actor)

    assert [(question, answer) for question, answer, _ in history] == [
        ("Question 1", "Older answer"),
        ("Question 3", "Answer at the boundary"),
        ("Question 22", "Latest answer"),
    ]


def test_ask_turn_evidence_visible_fails_closed_on_dangling(session_factory):
    # H-01 (Codex follow-up): a dangling citation (cited page/artifact gone)
    # must fail CLOSED — the stored answer was built from it and we cannot
    # confirm the reader was ever allowed to see it.

    with session_factory.begin() as session:
        workspace = _ws(session)
        owner = _actor("owner")
        wsid = workspace.id
        # A citation to a non-existent page id.
        assert _cited_visible(session, [uuid4()], [], owner, wsid) is False
        # A citation to a non-existent artifact id.
        assert _cited_visible(session, [], [uuid4()], owner, wsid) is False
        # No citations at all: nothing to leak.
        assert _cited_visible(session, [], [], owner, wsid) is True
        # A newer answer records the version it read. An undone approval
        # closes that version while the page stays readable at its old one.
        page = _seed_page(session, wsid)
        versions = []
        for number, status in ((1, "superseded_snapshot"), (2, "closed")):
            version = ContextPageVersion(
                workspace_id=wsid,
                page_id=page.id,
                version_no=number,
                body_md=f"Version {number}",
                content_hash=f"ask-closed-v{number}",
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id=ACTOR_ID,
                version_status=status,
            )
            session.add(version)
            session.flush()
            versions.append(version)
        page.current_published_version_id = versions[0].id
        page.current_version_id = versions[0].id
        viewer = _actor("viewer")
        assert [
            ask_evidence_visible(
                session,
                context_refs=[(page.id, version.id)],
                artifact_ids=[],
                actor=viewer,
                workspace_id=wsid,
            )
            for version in versions
        ] == [True, False]


def test_ask_turn_evidence_keeps_ready_a_until_ready_b_supersedes_it(
    session_factory,
):
    # Codex round-11: the stored answer paraphrases the cited library evidence,
    # so the visibility check must fail closed when the source is later
    # archived/hidden or superseded by a newer version — trust alone under-gated
    # lifecycle and currency.

    with session_factory.begin() as session:
        workspace = _ws(session)
        owner = _actor("owner")
        wsid = workspace.id
        item, artifact = _seed_library(session, wsid)

        # Live source, cited version current: visible.
        assert _cited_visible(session, [], [artifact.id], owner, wsid) is True

        # Archived source: fail closed on lifecycle.
        item.lifecycle_status = "archived"
        session.flush()
        assert _cited_visible(session, [], [artifact.id], owner, wsid) is False

        # Un-archived with pending latest B: ready A remains canonical.
        item.lifecycle_status = "registered"
        v2 = LibraryItemVersion(
            workspace_id=item.workspace_id,
            library_item_id=item.id,
            version_no=2,
            content_hash="h2",
            raw_storage_ref="inline://raw2",
        )
        session.add(v2)
        session.flush()
        item.current_version_id = v2.id
        session.flush()
        assert _cited_visible(session, [], [artifact.id], owner, wsid) is True

        # Once B becomes the ready projection, evidence from A is superseded.
        v2.processing_status = "completed"
        item.current_ready_version_id = v2.id
        session.flush()
        assert _cited_visible(session, [], [artifact.id], owner, wsid) is False


def test_ask_forwards_permission_limited_but_not_search_only_warnings(session_factory):
    # permission_limited is a trust disclosure about the evidence the answer was
    # built on, so it forwards; unsupported search filters do not apply to an
    # Ask turn and remain on the search response only.
    with session_factory.begin() as session:
        workspace = _ws(session)
        page = _seed_page(session, workspace.id)
        service = AskService(
            search_service=FakeSemanticSearch(
                context=[_semantic_context_result(page.id)],
                warnings=["permission_limited", "unsupported_filter_tag"],
            )
        )
        turn, detail = _create_turn(
            service,
            session,
            workspace.id,
            "which deployment plan?",
            expected_warnings=["permission_limited"],
        )

    assert turn.warning_codes == ["permission_limited"]
    assert detail.warning_codes == ["permission_limited"]


def test_ask_resolves_library_item_result_to_artifact_id(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        item, artifact = _seed_library(session, workspace.id)
        # As the indexer stores it: cut from the canonical version's text.
        chunk = ContentChunk(
            workspace_id=workspace.id,
            document_kind="library_item",
            document_id=item.id,
            source_version_id=artifact.library_item_version_id,
            source_content_hash="h1",
            ordinal=0,
            chunk_text="Body",
            chunk_text_hash="body",
        )
        session.add(chunk)
        session.flush()
        hit = _semantic_library_result(item.id).model_copy(
            update={
                "version_id": artifact.library_item_version_id,
                "source_ref": {
                    "kind": "content_chunk",
                    "id": str(chunk.id),
                    "document_id": str(item.id),
                },
            }
        )
        service = AskService(search_service=FakeSemanticSearch(library=[hit]))
        turn, detail = _create_turn(
            service, session, workspace.id, "what does the doc say?"
        )
        # A chunk replaced by a newer conversion no longer proves the snippet.
        session.delete(chunk)
        session.flush()
        _stale_turn, stale = _create_turn(
            service,
            session,
            workspace.id,
            "what does the doc say?",
            expected_warnings=["evidence_not_citable"],
        )
        assert (stale.cited_library_artifact_ids, stale.retrieval_trace) == ([], [])
        cited_artifacts = session.scalars(
            select(AskTurnCitation.target_id)
            .where(AskTurnCitation.ask_turn_id == turn.id)
            .where(AskTurnCitation.target_kind == "library_artifact")
            .order_by(AskTurnCitation.rank)
        ).all()
    assert cited_artifacts == [artifact.id]
    assert detail.retrieval_trace[0]["id"] == str(artifact.id)
    assert not {"version_id", "version_status", "citation_available"} & (
        detail.retrieval_trace[0].keys()
    )
    assert detail.fallback_disclosure is True


def test_library_hit_without_artifact_is_evidence_not_coverage_gap(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        item = LibraryItem(
            workspace_id=workspace.id,
            connector_type="upload",
            uri="upload://pending.md",
            title="Pending extraction",
        )
        session.add(item)
        session.flush()
        service = AskService(
            search_service=FakeSemanticSearch(
                library=[_semantic_library_result(item.id)]
            )
        )
        turn, detail = _create_turn(
            service,
            session,
            workspace.id,
            "what is pending extraction?",
            expected_warnings=["evidence_not_citable"],
        )
        citations = session.scalars(
            select(AskTurnCitation).where(AskTurnCitation.ask_turn_id == turn.id)
        ).all()

        assert citations == []
        # An unproven hit is not shown: it could not be hidden later.
        assert detail.retrieval_trace == []
        assert detail.placement_confidence == "medium"
        assert session.scalar(select(func.count(KnowledgeCoverageGap.id))) == 0
        assert session.scalar(select(func.count(ClientDelegatedTask.id))) == 0


def test_ask_graph_context_is_bounded_and_actor_visible(
    session_factory,
    page_service,
):
    linked = page_service.write_page(
        workspace_slug="default",
        slug="ask-graph-linked",
        title="Ask Graph Linked",
        body_md="# Ask Graph Linked\n\nPublished.",
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )
    with session_factory.begin() as session:
        workspace = _ws(session)
        hidden = ContextPage(
            workspace_id=workspace.id,
            slug="ask-graph-hidden",
            title="Ask Graph Hidden",
            page_type="concept",
            lifecycle_status="draft",
        )
        session.add(hidden)
        session.flush()
        hidden_version = ContextPageVersion(
            workspace_id=hidden.workspace_id,
            page_id=hidden.id,
            version_no=1,
            body_md="# Ask Graph Hidden\n\nDraft.",
            content_hash="ask-graph-hidden-v1",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="draft",
        )
        session.add(hidden_version)
        session.flush()
        hidden.current_version_id = hidden_version.id
        hidden.latest_draft_version_id = hidden_version.id
        hidden_id = hidden.id

    seed = page_service.write_page(
        workspace_slug="default",
        slug="ask-graph-seed",
        title="Ask Graph Seed",
        body_md=(
            "# Ask Graph Seed\n\nSee [[ask-graph-linked]] and [[ask-graph-hidden]]."
        ),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor_provenance="browser_session",
    )

    with session_factory.begin() as session:
        workspace = _ws(session)
        service = AskService(
            search_service=FakeSemanticSearch(
                context=[_semantic_context_result(seed.id, seed.version_id)]
            ),
            graph_service=GraphService(),
        )
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace.id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=_actor("editor"),
        )
        editor_turn, warnings = create_turn_in_session(
            service,
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(user_message="show graph evidence"),
            actor_kind="human",
            actor_id=ACTOR_ID,
            actor=_actor("editor"),
        )
        viewer_session = service.reader.get_session(
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            actor=_actor("viewer"),
        )

    assert warnings == []
    assert len(editor_turn.graph_context) <= 5
    assert {item.id for item in editor_turn.graph_context} == {
        linked.id,
        hidden_id,
    }
    assert {item.id for item in viewer_session.turns[0].graph_context} == {linked.id}


def test_ask_graph_context_is_empty_without_context_citation(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        service = AskService(
            search_service=FakeSemanticSearch(),
            graph_service=GraphService(),
        )
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace.id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=ACTOR_ID,
        )
        detail, warnings = create_turn_in_session(
            service,
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(user_message="no matching evidence"),
            actor_kind="human",
            actor_id=ACTOR_ID,
        )
    assert warnings == ["coverage_gap_recorded"]
    assert detail.graph_context == []


def test_deterministic_no_evidence_message_uses_workspace_language(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        workspace.default_language = "ko"
        service = AskService(search_service=FakeSemanticSearch())
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace.id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=ACTOR_ID,
        )
        detail, warnings = create_turn_in_session(
            service,
            session=session,
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            request=AskTurnCreate(user_message="근거 없는 질문"),
            actor_kind="human",
            actor_id=ACTOR_ID,
        )

    assert warnings == ["coverage_gap_recorded"]
    assert detail.assistant_message == (
        "일치하는 Context 또는 Library 근거를 찾지 못했습니다."
    )


def test_session_detail_batches_graph_context_for_all_turns(session_factory):
    class BatchGraphSpy:
        def __init__(self):
            self.calls = 0
            self.page_ids = []

        def context_pages_graph_context(self, _session, _workspace_id, **kwargs):
            self.calls += 1
            self.page_ids = kwargs["page_ids"]
            return {page_id: [] for page_id in self.page_ids}

        def context_page_graph_context(self, *_args, **_kwargs):
            raise AssertionError("session GET must use the batch graph API")

    with session_factory.begin() as session:
        workspace = _ws(session)
        seed = _seed_page(session, workspace.id)
        version = ContextPageVersion(
            workspace_id=workspace.id,
            page_id=seed.id,
            version_no=1,
            body_md="# Deployment Plan\n\nVisible source.",
            content_hash="ask-link-target-v1",
            actor_type="human",
            created_by_actor_kind="human",
            created_by_actor_id=ACTOR_ID,
            version_status="published_snapshot",
        )
        session.add(version)
        session.flush()
        seed.current_version_id = version.id
        seed.current_published_version_id = version.id
        # Budget exception: this existing DB fixture needs real published-page
        # provenance to prove Ask exposes only a confirmed same-workspace link
        # and omits an external target. Pure projection tests cannot verify the
        # service's publication and source-page checks; both links share this
        # one existing fixture and add no separate DB scenario.
        graph = BatchGraphSpy()
        service = AskService(
            search_service=FakeSemanticSearch(),
            graph_service=graph,
        )
        ask_session = service.sessions.create_session(
            session=session,
            workspace_id=workspace.id,
            request=AskSessionCreate(),
            actor_kind="human",
            actor_id=ACTOR_ID,
        )
        for turn_no in range(1, 51):
            turn = AskTurn(
                workspace_id=workspace.id,
                ask_session_id=ask_session.id,
                turn_no=turn_no,
                user_message=f"Question {turn_no}",
                assistant_message=(
                    f"Answer {turn_no}"
                    if turn_no != 1
                    else (
                        f"[Grounding](/context?target={seed.id}) "
                        "[outside](https://outside.example/secret)"
                    )
                ),
                placement_confidence="medium",
                input_evidence=AskEvidence(
                    context=frozenset({(seed.id, version.id)})
                ).to_record(),
            )
            session.add(turn)
            session.flush()
            session.add(
                AskTurnCitation(
                    workspace_id=turn.workspace_id,
                    ask_turn_id=turn.id,
                    target_kind="context_page",
                    target_id=seed.id,
                    rank=0,
                )
            )
        detail = service.reader.get_session(
            session,
            workspace.id,
            ask_session.id,
            actor=_actor("viewer"),
        )

    assert len(detail.turns) == 50
    assert graph.calls == 1
    assert graph.page_ids == [seed.id]
    assert len(detail.turns[0].link_targets) == 1
    link_target = detail.turns[0].link_targets[0]
    assert link_target.locator == f"/context?target={seed.id}"
    assert link_target.href == f"/p/{workspace.id}/{seed.id}"
    assert link_target.target_page_id == seed.id
    assert link_target.state == "ok"
