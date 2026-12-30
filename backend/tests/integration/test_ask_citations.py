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
from sqlalchemy import func, select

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
from backend.services.graph.service import GraphService
from backend.services.read_errors import ReadNotFoundError
from backend.services.search.service import SearchService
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


def _version(session, page, status, body, number=1):
    version = ContextPageVersion(
        workspace_id=page.workspace_id,
        page_id=page.id,
        parent_version_id=page.current_version_id,
        version_no=number,
        body_md=body,
        content_hash=f"{page.slug}-{number}",
        actor_type="human",
        created_by_actor_kind="human",
        created_by_actor_id=ACTOR_ID,
        version_status=status,
    )
    session.add(version)
    session.flush()
    if status == "draft":
        page.latest_draft_version_id = version.id
    elif status != "closed":
        page.current_published_version_id = version.id
    if page.current_version_id is None:
        page.current_version_id = version.id
    session.flush()
    return version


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


def _cited_visible(session, page_ids, artifact_ids, actor, workspace_id) -> bool:
    return ask_evidence_visible(
        session,
        context_refs=[(page_id, None) for page_id in page_ids],
        artifact_ids=artifact_ids,
        actor=actor,
        workspace_id=workspace_id,
    )


def _ask_session(service, session, workspace_id, actor=None):
    return service.sessions.create_session(
        session=session,
        workspace_id=workspace_id,
        request=AskSessionCreate(),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor=actor,
    )


def _create_turn(service, session, workspace_id, message, *, actor=None):
    ask_session = _ask_session(service, session, workspace_id, actor)
    detail, _ = create_turn_in_session(
        service,
        session=session,
        workspace_id=workspace_id,
        ask_session_id=ask_session.id,
        request=AskTurnCreate(user_message=message),
        actor_kind="human",
        actor_id=ACTOR_ID,
        actor=actor,
    )
    return detail


def test_proposal_evidence_visible_rejects_cross_workspace_turn(session_factory):
    from backend.services.context_ingress_service import _proposal_evidence_visible

    with session_factory.begin() as session:
        workspace = _ws(session)
        service = AskService(search_service=FakeSemanticSearch())
        turn = _create_turn(service, session, workspace.id, "cross-workspace check")
        owner = _actor("owner")

        # Correct proposal workspace: the (uncited) turn is visible.
        assert _proposal_evidence_visible(session, turn.id, owner, workspace.id) is True
        # A foreign proposal workspace must fail closed on the mismatch.
        assert _proposal_evidence_visible(session, turn.id, owner, uuid4()) is False


def test_ask_passes_actor_to_every_search_lane(session_factory):
    search = FakeSemanticSearch()
    actor = _actor("viewer")
    with session_factory.begin() as session:
        service = AskService(search_service=search)
        _create_turn(
            service, session, _ws(session).id, "actor visibility check", actor=actor
        )

    assert search.actors
    assert all(observed is actor for observed in search.actors)


def test_ask_cites_page_id_for_semantic_chunk_result(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        page = _seed_page(session, workspace.id)
        published_version = _version(
            session, page, "published_snapshot", "Rollout guidance"
        )
        draft_version = _version(
            session, page, "draft", "Unpublished draft evidence must not be cited", 2
        )
        published = _semantic_context_result(page.id, published_version.id).model_copy(
            update={"version_status": "published_snapshot"}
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

        search = SearchService(retrievers=[SemanticRetriever()])
        service = AskService(search_service=search)
        detail = _create_turn(
            service,
            session,
            workspace.id,
            "how do we roll out?",
            actor=_actor("owner"),
        )
    assert detail.cited_context_page_ids == [page.id]
    assert len(detail.retrieval_trace) == 1
    assert detail.retrieval_trace[0]["id"] == str(page.id)
    assert detail.retrieval_trace[0]["version_id"] == str(published.version_id)
    assert "Unpublished draft evidence" not in detail.assistant_message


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
        version = _version(session, draft, "draft", "Draft evidence body.")
        draft_id = draft.id
        public = _seed_page(session, workspace.id)
        published = _version(session, public, "published_snapshot", "Rollback guidance")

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
        actor = _actor("editor")
        ask_session = _ask_session(service, session, workspace.id, actor)

        def ask(message, model=None):
            detail, _ = create_turn_in_session(
                service,
                session=session,
                workspace_id=workspace.id,
                ask_session_id=ask_session.id,
                request=AskTurnCreate(user_message=message),
                actor_kind="human",
                actor_id=ACTOR_ID,
                actor=actor,
                binding=model,
            )
            return detail

        ask("what is the plan?", binding)
        search._context = [_semantic_context_result(public.id, published.id)]
        ask("find rollback guidance")
        follow_up = ask("how do I roll it back?", binding)
        # The model saw the earlier exchange and the follow-up with its pack.
        *history, _question = port.calls[1]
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
        assert restricted.source_ref.id is None
        assert restricted.proposed_title != proposal.proposed_title
        assert restricted.placement_reason is None
        assert restricted.alternatives == []
        editor_detail = service.reader.get_session(
            session, workspace.id, ask_session.id, actor
        )
        viewer_detail = service.reader.get_session(
            session, workspace.id, ask_session.id, _actor("viewer")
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
    assert viewer_turn.retrieval_trace == []
    assert viewer_turn.assistant_message != editor_turn.assistant_message


def test_ask_history_resumes_after_turns_with_the_same_execution_time(session_factory):
    service = AskService()
    actor = _actor("editor")
    with session_factory.begin() as session:
        workspace = _ws(session)
        ask_session = _ask_session(service, session, workspace.id, actor)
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
    with session_factory.begin() as session:
        workspace = _ws(session)
        owner = _actor("owner")
        wsid = workspace.id
        # A citation to a non-existent page id.
        assert _cited_visible(session, [uuid4()], [], owner, wsid) is False
        # A citation to a non-existent artifact id.
        assert _cited_visible(session, [], [uuid4()], owner, wsid) is False
        # A newer answer records the version it read. An undone approval
        # closes that version while the page stays readable at its old one.
        page = _seed_page(session, wsid)
        versions = [
            _version(session, page, "superseded_snapshot", "Version 1"),
            _version(session, page, "closed", "Version 2", 2),
        ]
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
        detail = _create_turn(service, session, workspace.id, "which deployment plan?")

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
        hit = RankedResult(
            id=chunk.id,
            type="library_item",
            title="Doc",
            snippet="Body",
            score=1.0,
            citation_available=True,
            version_id=artifact.library_item_version_id,
            source_ref={
                "kind": "content_chunk",
                "id": str(chunk.id),
                "document_id": str(item.id),
            },
        )
        service = AskService(search_service=FakeSemanticSearch(library=[hit]))
        detail = _create_turn(service, session, workspace.id, "what does the doc say?")
        # A chunk replaced by a newer conversion no longer proves the snippet.
        session.delete(chunk)
        session.flush()
        stale = _create_turn(service, session, workspace.id, "what does the doc say?")
        assert stale.warning_codes == ["evidence_not_citable"]
        assert (stale.cited_library_artifact_ids, stale.retrieval_trace) == ([], [])
        assert session.scalar(select(func.count(KnowledgeCoverageGap.id))) == 0
        assert session.scalar(select(func.count(ClientDelegatedTask.id))) == 0

    assert detail.cited_library_artifact_ids == [artifact.id]
    assert detail.retrieval_trace[0]["id"] == str(artifact.id)
    assert "version_id" not in detail.retrieval_trace[0]
    assert detail.fallback_disclosure is True


def test_ask_graph_context_is_actor_visible(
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
        _version(session, hidden, "draft", "# Ask Graph Hidden\n\nDraft.")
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
        editor_turn = _create_turn(
            service,
            session,
            workspace.id,
            "show graph evidence",
            actor=_actor("editor"),
        )
        viewer_session = service.reader.get_session(
            session, workspace.id, editor_turn.ask_session_id, _actor("viewer")
        )

    assert {item.id for item in editor_turn.graph_context} == {
        linked.id,
        hidden_id,
    }
    assert {item.id for item in viewer_session.turns[0].graph_context} == {linked.id}


def test_deterministic_no_evidence_message_uses_workspace_language(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        workspace.default_language = "ko"
        service = AskService(search_service=FakeSemanticSearch())
        detail = _create_turn(service, session, workspace.id, "근거 없는 질문")

    assert any("가" <= char <= "힣" for char in detail.assistant_message)


def test_session_detail_only_links_confirmed_context_targets(session_factory):
    with session_factory.begin() as session:
        workspace = _ws(session)
        seed = _seed_page(session, workspace.id)
        version = _version(session, seed, "published_snapshot", "Visible source.")
        service = AskService()
        ask_session = _ask_session(service, session, workspace.id)
        turn = AskTurn(
            workspace_id=workspace.id,
            ask_session_id=ask_session.id,
            turn_no=1,
            user_message="Question 1",
            assistant_message=(
                f"[Grounding](/context?target={seed.id}) "
                "[outside](https://outside.example/secret)"
            ),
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
            session, workspace.id, ask_session.id, actor=_actor("viewer")
        )

    assert len(detail.turns[0].link_targets) == 1
    link_target = detail.turns[0].link_targets[0]
    assert link_target.locator == f"/context?target={seed.id}"
    assert link_target.href == f"/p/{workspace.id}/{seed.id}"
    assert link_target.target_page_id == seed.id
    assert link_target.state == "ok"
