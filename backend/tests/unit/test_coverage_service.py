from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker

from backend.models.base import Base
from backend.models.coverage import KnowledgeCoverageGap
from backend.models.delegated_task import ClientDelegatedTask
from backend.models.library import LibraryItem, LibraryItemVersion
from backend.models.workspace import Workspace
from backend.policy.auth import ActorContext
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.agent.coverage_service import (
    coverage_candidate_visible,
    list_coverage_gaps,
    record_coverage_gap,
    resolve_coverage_gap,
)


def _workspace_id(session):
    return session.scalar(select(Workspace.id).where(Workspace.slug == "default"))


def _owner(workspace_id):
    return ActorContext(
        actor_kind="system",
        actor_id="owner",
        scopes=("*",),
        workspace_id=workspace_id,
        workspace_role="owner",
        role="owner",
    )


def _library_item(session, workspace_id, *, trust="trusted", status="registered"):
    item = LibraryItem(
        workspace_id=workspace_id,
        connector_type="upload",
        format_hint="pdf",
        uri="https://example.com/coverage.pdf",
        title="Coverage Source",
        trust_level=trust,
        lifecycle_status=status,
    )
    session.add(item)
    session.flush()
    return item


def _store_candidate(session, workspace_id, item):
    candidate = {"id": str(item.id), "kind": "library_item", "title": item.title}
    gap = KnowledgeCoverageGap(
        workspace_id=workspace_id,
        query_norm="missing concept",
        surface="ask",
        nearest_candidates=[candidate],
    )
    session.add(gap)
    session.flush()
    return gap


def test_list_coverage_gaps_filters_restricted_candidates_by_actor(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        item = _library_item(session, wsid, trust="restricted")
        _store_candidate(session, wsid, item)

    viewer = ActorContext(
        actor_kind="human",
        actor_id="viewer",
        token_kind="session",
        scopes=("read",),
        workspace_id=wsid,
        workspace_role="viewer",
        role="viewer",
    )
    with session_factory() as session:
        viewer_gaps = list_coverage_gaps(session, workspace_id=wsid, actor=viewer)
        owner_gaps = list_coverage_gaps(session, workspace_id=wsid, actor=_owner(wsid))

    assert viewer_gaps.items[0].nearest_candidates == []
    assert len(owner_gaps.items[0].nearest_candidates) == 1


def test_list_coverage_gaps_hides_foreign_candidate_without_mutating_gap(
    session_factory,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        foreign_workspace = Workspace(
            slug="coverage-candidate-foreign",
            title="Coverage candidate foreign",
            name="Coverage candidate foreign",
        )
        session.add(foreign_workspace)
        session.flush()
        foreign_item = _library_item(session, foreign_workspace.id)
        gap = _store_candidate(session, workspace_id, foreign_item)
        stored = list(gap.nearest_candidates)

        result = list_coverage_gaps(session, workspace_id=workspace_id)

        assert result.items[0].nearest_candidates == []
        assert gap.nearest_candidates == stored


def test_list_coverage_gaps_drops_archived(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        archived = _library_item(session, wsid, status="archived")
        _store_candidate(session, wsid, archived)

    with session_factory() as session:
        gaps = list_coverage_gaps(session, workspace_id=wsid, actor=_owner(wsid))

    assert gaps.items[0].nearest_candidates == []


def test_coverage_candidate_rejects_superseded_library_version(session_factory):
    with session_factory.begin() as session:
        wsid = _workspace_id(session)
        item = _library_item(session, wsid)
        v1 = LibraryItemVersion(
            workspace_id=wsid,
            library_item_id=item.id,
            version_no=1,
            content_hash="h1",
            raw_storage_ref="inline://r1",
        )
        v2 = LibraryItemVersion(
            workspace_id=wsid,
            library_item_id=item.id,
            version_no=2,
            content_hash="h2",
            raw_storage_ref="inline://r2",
            processing_status="completed",
        )
        session.add_all([v1, v2])
        session.flush()
        item.current_version_id = v2.id
        item.current_ready_version_id = v2.id
        session.flush()
        v1_id, v2_id = str(v1.id), str(v2.id)

    owner = _owner(wsid)
    with session_factory() as session:
        assert (
            coverage_candidate_visible(
                session, {"id": v2_id, "kind": "library_item_version"}, owner, wsid
            )
            is True
        )
        assert (
            coverage_candidate_visible(
                session, {"id": v1_id, "kind": "library_item_version"}, owner, wsid
            )
            is False
        )


def test_repeated_coverage_gap_updates_open_row_and_single_task(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        first = record_coverage_gap(
            session,
            workspace_id=workspace_id,
            query="  Missing   Concept  ",
            surface="search_rest",
            tried_lanes=["entity", "keyword"],
            nearest_candidates=[],
        )
        second = record_coverage_gap(
            session,
            workspace_id=workspace_id,
            query="missing concept",
            surface="search_mcp",
            tried_lanes=["keyword", "grep_wiki"],
            nearest_candidates=[{"title": "Near"}],
        )

        assert second.id == first.id
        assert second.hit_count == 2
        assert second.surface == "search_rest"
        assert second.tried_lanes == ["entity", "keyword", "grep_wiki"]
        assert second.nearest_candidates == [{"title": "Near"}]
        assert session.scalar(select(func.count(KnowledgeCoverageGap.id))) == 1
        assert session.scalar(select(func.count(ClientDelegatedTask.id))) == 1


def test_coverage_gap_ignores_normalized_queries_shorter_than_three(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)

        gap = record_coverage_gap(
            session,
            workspace_id=workspace_id,
            query="ab",
            surface="ask",
            tried_lanes=[],
            nearest_candidates=[],
        )

        assert gap is None
        assert session.scalar(select(func.count(KnowledgeCoverageGap.id))) == 0
        assert session.scalar(select(func.count(ClientDelegatedTask.id))) == 0


def test_successful_query_resolves_gap_and_expires_pending_task(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        gap = record_coverage_gap(
            session,
            workspace_id=workspace_id,
            query="Previously Missing Concept",
            surface="search_rest",
            tried_lanes=["entity", "keyword"],
            nearest_candidates=[],
        )
        task = session.scalar(
            select(ClientDelegatedTask).where(ClientDelegatedTask.target_id == gap.id)
        )
        task.status = "leased"
        task.lease_expires_at = gap.created_at
        session.flush()

        resolved = resolve_coverage_gap(
            session,
            workspace_id=workspace_id,
            query=" previously   missing concept ",
        )

        assert resolved == 1
        assert gap.status == "resolved"
        assert gap.resolved_at is not None
        assert task.status == "expired"
        assert task.lease_expires_at is None
        assert (
            resolve_coverage_gap(
                session,
                workspace_id=workspace_id,
                query="Previously Missing Concept",
            )
            == 0
        )


def test_concurrent_coverage_gap_upsert_keeps_one_open_row_and_task(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'coverage-race.db'}",
        connect_args={"check_same_thread": False, "timeout": 10},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory.begin() as session:
        workspace_id = seed_default_workspace(session).id

    barrier = Barrier(2, timeout=30)

    def record(surface: str):
        with factory.begin() as session:
            barrier.wait(timeout=5)
            gap = record_coverage_gap(
                session,
                workspace_id=workspace_id,
                query="Concurrent Missing Concept",
                surface=surface,
                tried_lanes=[surface],
                nearest_candidates=[],
            )
            assert gap is not None
            return gap.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        gap_ids = list(pool.map(record, ("search_rest", "search_mcp")))

    with factory() as session:
        gap = session.scalar(select(KnowledgeCoverageGap))
        assert gap_ids == [gap.id, gap.id]
        assert gap.hit_count == 2
        assert session.scalar(select(func.count(KnowledgeCoverageGap.id))) == 1
        assert session.scalar(select(func.count(ClientDelegatedTask.id))) == 1


def test_coverage_gap_list_links_staged_finding(session_factory):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        gap = record_coverage_gap(
            session,
            workspace_id=workspace_id,
            query="Missing linked concept",
            surface="search_rest",
            tried_lanes=["entity"],
            nearest_candidates=[],
        )
        task = session.scalar(
            select(ClientDelegatedTask).where(ClientDelegatedTask.target_id == gap.id)
        )
        finding_id = gap.id
        task.status = "staged"
        task.result_ref = f"lint_finding:{finding_id}"
        session.flush()

        result = list_coverage_gaps(session, workspace_id=workspace_id)

    assert result.items[0].finding_id == finding_id


def test_coverage_gap_resolved_alias_includes_triaged_and_reports_truncation(
    session_factory,
):
    with session_factory.begin() as session:
        workspace_id = _workspace_id(session)
        session.add_all(
            KnowledgeCoverageGap(
                workspace_id=workspace_id,
                query_norm=f"triaged-gap-{index}",
                surface="search_rest",
                status="triaged",
            )
            for index in range(2)
        )
        session.add(
            KnowledgeCoverageGap(
                workspace_id=workspace_id,
                query_norm="still-open",
                surface="search_mcp",
                status="open",
                hit_count=100,
            )
        )
        session.flush()

        result = list_coverage_gaps(
            session,
            workspace_id=workspace_id,
            status="resolved",
            limit=1,
        )

    assert len(result.items) == 1
    assert result.has_more is True
    assert result.items[0].status == "triaged"
