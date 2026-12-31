"""Sprint-4 C2: deterministic planner, direct resolver and trigram lane."""

from functools import partial
from uuid import uuid4

import pytest
from sqlalchemy import select

from backend.llm.base import RerankResponse, RerankResult
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.schemas.context_write import WriteDraftRequest
from backend.schemas.read import RankedResult, SearchFilters
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context.page_service import PageService
from backend.services.context.write_service import ContextWriteService
from backend.services.search.query import QueryPlan
from backend.services.search.service import SearchService

pytestmark = pytest.mark.integration


class StaticRetriever:
    def __init__(self, results=()):
        self.results = results

    def supported_modes(self):
        return {"keyword"}

    def retrieve(self, **_kwargs):
        return list(self.results)


class RecordingReranker:
    def __init__(self):
        self.documents: list[str] = []

    def rerank(self, request):
        self.documents = list(request.documents)
        return RerankResponse(
            provider="test",
            model="test",
            results=[
                RerankResult(index=index, score=float(len(request.documents) - index))
                for index in range(len(request.documents))
            ],
        )


def _workspace_id(session):
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _actor(role: str) -> ActorContext:
    return ActorContext(
        actor_kind="human",
        actor_id=f"planner-{role}",
        token_kind="session",
        scopes=(),
        workspace_role=role,
        role=role,
    )


def _page(session_factory, slug, title, *, page_type="concept", workspace="default"):
    return PageService(session_factory).write_page(
        workspace_slug=workspace,
        slug=slug,
        title=title,
        body_md=f"# {title}",
        page_type=page_type,
        actor_kind="human",
        actor_id="planner-test",
        actor_provenance="browser_session",
    )


def _search(session):
    return partial(
        SearchService(retrievers=[StaticRetriever()]).search,
        session=session,
        workspace_id=_workspace_id(session),
        scope="context_page",
    )


def test_query_plan_recognizes_korean_overview():
    assert QueryPlan.build("결제 시스템 전체 구조").intent == "overview"


def test_direct_path_and_slug_short_circuit_fallback(session_factory):
    page = _page(session_factory, "direct-runbook", "Direct Runbook")
    with session_factory() as session:
        search = _search(session)
        by_path = search(query=f"/p/{_workspace_id(session)}/{page.id}")
        by_slug = search(query="direct-runbook")

    assert [result.id for result in by_path.ranked_results] == [page.id]
    assert [result.id for result in by_slug.ranked_results] == [page.id]
    assert by_path.ranked_results[0].match_reason == "exact_id"
    assert by_slug.ranked_results[0].match_reason == "exact_slug"
    assert by_path.tried_lanes == by_slug.tried_lanes == ["direct"]


def test_bare_slug_collision_returns_ranked_matches_but_explicit_path_stays_direct(
    session_factory,
):
    slug_page = _page(session_factory, "pipeline", "Pipeline Runtime")
    title_page = _page(session_factory, "pipeline-overview", "Pipeline")

    with session_factory() as session:
        search = _search(session)
        ambiguous = search(query="pipeline")
        quoted = search(query='"Pipeline"')
        explicit = search(query=str(slug_page.id))

    expected_ids = {slug_page.id, title_page.id}
    assert {result.id for result in ambiguous.ranked_results} == expected_ids
    assert {result.id for result in quoted.ranked_results} == expected_ids
    assert [result.match_reason for result in ambiguous.ranked_results] == [
        "exact_slug",
        "exact_title",
    ]
    assert [result.id for result in explicit.ranked_results] == [slug_page.id]
    assert explicit.ranked_results[0].match_reason == "exact_id"
    assert explicit.tried_lanes == ["direct"]


def test_direct_uuid_rechecks_workspace_and_draft_visibility(session_factory):
    with session_factory.begin() as session:
        default_workspace_id = _workspace_id(session)
        other = seed_default_workspace(
            session,
            slug="planner-other",
            title="Planner Other",
        )
        draft = ContextWriteService().write_draft(
            session=session,
            workspace_id=default_workspace_id,
            request=WriteDraftRequest(
                title="Direct Private Draft",
                page_type="concept",
                body_markdown="# Direct Private Draft\n\nDraft body.",
                reason="direct visibility test",
            ),
            actor_kind="human",
            actor_id="planner-test",
            actor_role="owner",
        )
    other_page = _page(
        session_factory,
        "other-workspace-page",
        "Other Workspace Page",
        workspace=other.slug,
    )
    with session_factory() as session:
        search = _search(session)
        viewer_draft = search(query=str(draft.page_id), actor=_actor("viewer"))
        editor_draft = search(query=str(draft.page_id), actor=_actor("editor"))
        cross_workspace = search(query=str(other_page.id), actor=_actor("editor"))

    assert viewer_draft.ranked_results == []
    assert [result.id for result in editor_draft.ranked_results] == [draft.page_id]
    assert cross_workspace.ranked_results == []


def test_trigram_partial_and_query_length_limits(session_factory):
    target = _page(session_factory, "deployment-checklist", "Deployment Checklist")
    short = _page(session_factory, "database-reference", "DB")

    with session_factory() as session:
        search = _search(session)
        partial_match = search(query="ployment check")
        exact_short = search(query="DB")
        short_miss = search(query="DP")
        long_name_miss = search(query="x" * 161)

    assert partial_match.ranked_results[0].id == target.id
    assert partial_match.ranked_results[0].match_reason == "trigram"
    assert exact_short.ranked_results[0].id == short.id
    assert exact_short.ranked_results[0].match_reason == "exact_title"
    assert short_miss.ranked_results == []
    assert "trigram" not in short_miss.tried_lanes
    assert "trigram" not in long_name_miss.tried_lanes


def test_trigram_rechecks_filters_and_draft_visibility(session_factory):
    concept = _page(session_factory, "incident-playbook", "Incident Playbook")
    _page(
        session_factory, "incident-decision", "Incident Decision", page_type="decision"
    )

    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        draft = ContextWriteService().write_draft(
            session=session,
            workspace_id=workspace_id,
            request=WriteDraftRequest(
                title="Private Incident Guide",
                page_type="concept",
                body_markdown="# Private Incident Guide\n\nDraft only.",
                reason="planner visibility test",
            ),
            actor_kind="human",
            actor_id="planner-test",
            actor_role="owner",
        )

    with session_factory() as session:
        search = _search(session)
        filtered = search(
            query="Incidnt Playboo",
            filters=SearchFilters(context_type=["concept"]),
            actor=_actor("viewer"),
        )
        viewer = search(query="Privte Incident Guid", actor=_actor("viewer"))
        editor = search(query="Privte Incident Guid", actor=_actor("editor"))

    assert filtered.ranked_results[0].id == concept.id
    assert all(result.concept_type == "concept" for result in filtered.ranked_results)
    assert draft.page_id not in {result.id for result in viewer.ranked_results}
    assert draft.page_id in {result.id for result in editor.ranked_results}


def test_reranker_receives_fallback_candidates_but_not_trigram_pin(
    session_factory,
):
    target = _page(
        session_factory, "rerank-deployment-checklist", "Rerank Deployment Checklist"
    )
    fallback = [
        RankedResult(
            id=uuid4(),
            type="context_page",
            title=f"Fallback {index}",
            snippet="fallback body",
            score=float(2 - index),
            citation_available=True,
        )
        for index in range(2)
    ]
    reranker = RecordingReranker()
    service = SearchService(
        retrievers=[StaticRetriever(fallback)],
        reranker=reranker,
    )

    with session_factory() as session:
        payload = service.search(
            session=session,
            workspace_id=_workspace_id(session),
            query="Rerank Deploymnt Checklis",
            scope="context_page",
        )

    assert payload.ranked_results[0].id == target.id
    assert reranker.documents == [
        "Fallback 0\nfallback body",
        "Fallback 1\nfallback body",
    ]
