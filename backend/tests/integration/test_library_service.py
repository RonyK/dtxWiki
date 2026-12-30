import pytest
from sqlalchemy import select

from backend.models.audit import AuditEvent
from backend.models.job import Job
from backend.models.library import LibraryItem, LibraryItemVersion
from backend.models.library_discovery import LibraryDiscoveryCandidate
from backend.models.workspace import Workspace
from backend.services.library.service import LibraryCandidateInput, LibraryService
from backend.utils.content_hash import content_hash


def _workspace(session):
    return session.scalar(select(Workspace).where(Workspace.slug == "default"))


def test_list_item_references_hidden_when_archived(session_factory):
    from backend.services.read_errors import ReadNotFoundError

    library_service = LibraryService()
    with session_factory.begin() as session:
        workspace = _workspace(session)
        item = LibraryItem(
            workspace_id=workspace.id,
            connector_type="web",
            uri="https://example.com/ref-archived",
            lifecycle_status="archived",
        )
        session.add(item)
        session.flush()
        with pytest.raises(ReadNotFoundError):
            library_service.list_item_references(session, workspace.id, item.id)


def test_list_library_items_excludes_archived_by_default(session_factory):
    from backend.services.read.domain_read import DomainReadService

    read_service = DomainReadService()
    with session_factory.begin() as session:
        workspace_id = _workspace(session).id
        archived = LibraryItem(
            workspace_id=workspace_id,
            connector_type="web",
            uri="https://example.com/archived-list",
            lifecycle_status="archived",
        )
        session.add(archived)
        session.flush()

        assert not read_service.list_library_items(session, workspace_id).items
        filtered = read_service.list_library_items(
            session, workspace_id, lifecycle="archived"
        )
        assert [item.id for item in filtered.items] == [archived.id]


def test_library_discovery_manual_policy_keeps_candidates_pending(session_factory):
    library_service = LibraryService()

    with session_factory.begin() as session:
        workspace = _workspace(session)
        library_service.run_discovery(
            session=session,
            workspace=workspace,
            run_token="manual-run-1",
            candidates=[
                LibraryCandidateInput(
                    canonical_uri="https://example.com/a",
                    title="A",
                    confidence="high",
                ),
            ],
        )

        candidate = session.scalar(select(LibraryDiscoveryCandidate))
        assert candidate.decision_status == "pending_review"
        assert session.scalar(select(LibraryItem)) is None


def test_library_discovery_normalizes_invalid_manual_review_policy_fail_closed(
    session_factory,
):
    with session_factory.begin() as session:
        workspace = _workspace(session)
        workspace.library_policy = {
            **workspace.library_policy,
            "manual_approval_required": 0,
        }
        LibraryService().run_discovery(
            session=session,
            workspace=workspace,
            run_token="invalid-manual-review-policy",
            candidates=[LibraryCandidateInput("https://example.com/fail-closed")],
        )
        candidate = session.scalar(select(LibraryDiscoveryCandidate))
        assert candidate.decision_status == "pending_review"
        assert session.scalar(select(LibraryItem)) is None


def test_library_discovery_auto_registers_sources_and_extraction_jobs(session_factory):
    library_service = LibraryService()

    with session_factory.begin() as session:
        workspace = _workspace(session)
        workspace.library_policy = {
            **workspace.library_policy,
            "manual_approval_required": False,
        }
        library_service.run_discovery(
            session=session,
            workspace=workspace,
            run_token="auto-run-1",
            candidates=[
                LibraryCandidateInput(
                    canonical_uri="https://example.com/accepted",
                    title="Accepted",
                    format_hint="html",
                    trust_level="trusted",
                    raw_text="# Accepted\n\nBody",
                )
            ],
        )
        candidate = session.scalar(select(LibraryDiscoveryCandidate))
        item = session.scalar(select(LibraryItem))
        version = session.scalar(select(LibraryItemVersion))
        job = session.scalar(select(Job).where(Job.job_type == "extraction"))

    assert candidate.decision_status == "accepted"
    assert candidate.accepted_library_item_id == item.id
    assert item.current_version_id == version.id
    assert version.content_hash == content_hash("# Accepted\n\nBody")
    assert job.status == "queued"
    assert job.target_ref == {
        "library_item_id": str(item.id),
        "library_item_version_id": str(version.id),
    }


def test_library_registration_reuses_same_content_version_and_job(session_factory):
    library_service = LibraryService()

    with session_factory.begin() as session:
        workspace = _workspace(session)

        def register():
            library_service.register_library_item(
                session, workspace.id, "https://example.com/reused", raw_text="same"
            )

        register()
        register()

    with session_factory.begin() as session:
        items = session.scalars(select(LibraryItem)).all()
        versions = session.scalars(select(LibraryItemVersion)).all()
        jobs = session.scalars(select(Job)).all()
        audits = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "library.item.register")
        ).all()

    assert len(items) == 1
    assert len(versions) == 1
    assert len(jobs) == 1
    assert len(audits) == 1


def test_library_registration_converges_after_stale_unique_check(
    session_factory,
    monkeypatch,
):
    library_service = LibraryService()

    with session_factory.begin() as session:
        workspace = _workspace(session)
        winner = library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/concurrent",
            title="Concurrent winner",
            raw_text="winner body",
        )

        lookup = library_service.get_library_item_by_uri

        def stale_then_current(**kwargs):
            monkeypatch.setattr(library_service, "get_library_item_by_uri", lookup)
            return None

        monkeypatch.setattr(
            library_service,
            "get_library_item_by_uri",
            stale_then_current,
        )
        converged = library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/concurrent",
            title="Concurrent loser",
            raw_text="loser body",
        )

    assert converged.library_item.id == winner.library_item.id
