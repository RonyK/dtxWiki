import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from typer.testing import CliRunner

from backend.app.bootstrap import ensure_data_dirs
from backend.app.container import DatabaseProvider
from backend.app.db import make_session_factory_from_settings
from backend.app.settings import Settings
from backend.media.adapters.sqlalchemy.reconcile import MediaInstallReconcileResult
from backend.models.audit import AuditEvent
from backend.models.base import Base
from backend.models.bundle import AgentInputBundle
from backend.models.job import Job, WorkspaceJobHint
from backend.models.library import LibraryArtifact, LibraryItem, LibraryItemVersion
from backend.models.lint import LintRun
from backend.models.mail import EmailOutbox
from backend.models.media import MediaInstallRequest, MediaStagingLease
from backend.models.user import User
from backend.models.workspace import MCPClient, Workspace
from backend.schemas.lint import LintRunCreateRequest
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.agent.bundle_expiration import BundleExpirationService
from backend.services.auth.credential_hashing import CredentialHasher
from backend.services.auth.mail_delivery import (
    OutboundMail,
    SMTPMailProvider,
)
from backend.services.jobs.job_hints import record_workspace_job_hint
from backend.services.jobs.job_queue import (
    DEFAULT_JOB_MAX_ATTEMPTS,
    JobQueueService,
)
from backend.services.library.service import LibraryService
from backend.services.lint.service import LintService
from backend.tests.utils.bootstrapped_sqlite import copy_migrated_sqlite
from backend.worker import entry as worker_entry
from backend.worker import periodic
from backend.worker.entry import app as worker_cli
from backend.worker.runtime import OneShotWorker
from backend.worker.tick import seed_due_jobs


def _prepare_database(database_url: str) -> None:
    """Leave an unseeded database at the head schema at ``database_url``.

    The same state ``bootstrap`` produces, from a copy of a once-built template:
    these tests drive the worker over jobs they seed themselves and do not test
    migration. The CLI invocations below still pass ``--skip-bootstrap`` as before.
    """

    ensure_data_dirs()
    copy_migrated_sqlite(Path(database_url.removeprefix("sqlite+pysqlite:///")))


def make_session_factory():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _add_expired_bundle(session, workspace_id, now):
    client = MCPClient(
        workspace_id=workspace_id,
        name="periodic-seeding-test-client",
        client_type="api_token",
        scopes=["mcp:read"],
        status="active",
    )
    session.add(client)
    session.flush()
    session.add(
        AgentInputBundle(
            workspace_id=workspace_id,
            client_id=client.id,
            task_intent="periodic seeding",
            token_budget=2048,
            ttl_seconds=3600,
            valid_until=now - timedelta(seconds=1),
        )
    )
    session.flush()


def test_due_tick_seeder_is_idempotent_and_honors_disabled_intervals():
    session_factory = make_session_factory()
    now = datetime(2026, 7, 12, 3, 0, tzinfo=UTC)
    settings = Settings(
        lint_tick_interval_hours=24,
        trail_tick_interval_hours=0,
        librarian_tick_interval_days=0,
        # Automatic reclamation is off; hourly Context drain still runs.
        context_media_orphan_retention_hours=0,
    )
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        first = seed_due_jobs(session, settings, now=now)
        second = seed_due_jobs(session, settings, now=now)
        _add_expired_bundle(session, workspace.id, now)
        with_due_bundle = seed_due_jobs(session, settings, now=now)
        same_bundle_bucket = seed_due_jobs(session, settings, now=now)

    assert [job.job_type for job in first] == [
        "lint_tick",
        "context_media_orphan_sweep",
    ]
    assert second == []
    assert [job.job_type for job in with_due_bundle] == ["bundle_expiration_sweep"]
    assert same_bundle_bucket == []


def test_due_tick_uses_configured_interval_and_ignores_manual_job_history():
    session_factory = make_session_factory()
    start = datetime(2026, 7, 12, 1, 0, tzinfo=UTC)
    settings = Settings(
        lint_tick_interval_hours=6,
        trail_tick_interval_hours=0,
        librarian_tick_interval_days=0,
        context_media_orphan_retention_hours=0,
    )
    queue = JobQueueService()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        first = seed_due_jobs(session, settings, now=start, job_queue=queue)
        queue.enqueue(
            session=session,
            workspace_id=workspace.id,
            job_type="lint_tick",
            trigger_type="manual",
            idempotency_key="manual-lint-run",
            target_ref={},
        )
        second = seed_due_jobs(
            session,
            settings,
            now=start + timedelta(hours=6),
            job_queue=queue,
        )

    assert any(job.job_type == "lint_tick" for job in first)
    assert any(job.job_type == "lint_tick" for job in second)


def test_due_tick_seeds_due_minute_maintenance_once_per_minute():
    session_factory = make_session_factory()
    start = datetime(2026, 7, 30, 0, 59, 59, tzinfo=UTC)
    settings = Settings(
        lint_tick_interval_hours=0,
        trail_tick_interval_hours=0,
        librarian_tick_interval_days=0,
        context_media_orphan_retention_hours=0,
    )
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        _add_expired_bundle(session, workspace.id, start)
        first = seed_due_jobs(session, settings, now=start)
        next_minute = seed_due_jobs(
            session,
            settings,
            now=start + timedelta(seconds=1),
        )

    assert [job.job_type for job in first] == [
        "context_media_orphan_sweep",
    ]
    assert [job.job_type for job in next_minute] == [
        "bundle_expiration_sweep",
        "context_media_orphan_sweep",
    ]


def test_due_tick_seeds_one_media_reconcile_job_for_every_workspace(monkeypatch):
    session_factory = make_session_factory()
    scheduled_for = datetime(2026, 7, 30, 1, 2, 3, tzinfo=UTC)
    settings = Settings(
        lint_tick_interval_hours=0,
        trail_tick_interval_hours=0,
        librarian_tick_interval_days=0,
    )
    with session_factory.begin() as session:
        first_workspace = seed_default_workspace(session)
        second_workspace = Workspace(
            slug="media-maintenance-other",
            title="Media maintenance other",
            name="Media maintenance other",
        )
        session.add(second_workspace)
        session.flush()
        for workspace in (first_workspace, second_workspace):
            staging_id = uuid4()
            session.add(
                MediaStagingLease(
                    workspace_id=workspace.id,
                    id=staging_id,
                    generation=1,
                    actor_id=uuid4(),
                    session_key="periodic-seeding",
                    idempotency_key=f"periodic:{staging_id}",
                    storage_key=f"stage/{workspace.id}/{staging_id}/1",
                    max_bytes=1,
                    byte_size=1,
                    sha256="a" * 64,
                    state="reserved",
                    expires_at=scheduled_for - timedelta(seconds=1),
                )
            )
            session.add(
                MediaInstallRequest(
                    workspace_id=workspace.id,
                    id=uuid4(),
                    idempotency_key=f"periodic:{staging_id}",
                    write_generation=1,
                    staging_id=staging_id,
                    staging_generation=1,
                    physical_charge_id=uuid4(),
                    blob_id=uuid4(),
                    blob_epoch=1,
                    inspection_id=uuid4(),
                    publish_generation=1,
                    state="pending",
                )
            )
        session.flush()

        bundle_rule = next(
            rule
            for rule in periodic.PERIODIC_JOBS
            if rule.job_type == "bundle_expiration_sweep"
        )

        def _bundle_probe(session, *, workspace_id, now):
            if workspace_id == first_workspace.id:
                # A database error in one precheck must allow that job while
                # preserving the other rules and workspace's registration.
                session.execute(text("SELECT * FROM missing_periodic_probe_table"))
            return bundle_rule.session_probe(
                session, workspace_id=workspace_id, now=now
            )

        monkeypatch.setattr(
            periodic,
            "PERIODIC_JOBS",
            tuple(
                replace(rule, session_probe=_bundle_probe)
                if rule is bundle_rule
                else rule
                for rule in periodic.PERIODIC_JOBS
            ),
        )
        seeded = seed_due_jobs(session, settings, now=scheduled_for)
        same_bucket = seed_due_jobs(session, settings, now=scheduled_for)

    reconcile_jobs = [
        job for job in seeded if job.job_type == "media_install_reconcile"
    ]
    assert {job.workspace_id for job in reconcile_jobs} == {
        first_workspace.id,
        second_workspace.id,
    }
    assert len(reconcile_jobs) == 2
    assert {
        job.workspace_id for job in seeded if job.job_type == "bundle_expiration_sweep"
    } == {first_workspace.id}
    assert same_bucket == []


def test_worker_run_once_does_not_seed_periodic_jobs(tmp_path, monkeypatch):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-once.db'}"
    _prepare_database(database_url)

    def _unexpected_seed(*_args, **_kwargs):
        raise AssertionError("run-once must not seed periodic jobs")

    monkeypatch.setattr(worker_entry, "_seed_due_jobs", _unexpected_seed)
    result = CliRunner().invoke(
        worker_cli,
        ["run-once", "--db", database_url, "--skip-bootstrap"],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout.strip()) == {"status": "idle"}


def test_worker_executes_queued_lint_run():
    session_factory = make_session_factory()
    queue = JobQueueService()
    worker = OneShotWorker(job_queue=queue)
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        queued = LintService(job_queue=queue).enqueue_run(
            session,
            workspace.id,
            LintRunCreateRequest(),
            actor_kind="human",
            actor_id="test-user",
        )
        worker.dispatch_once(session, workspace_id=workspace.id)

    with session_factory() as session:
        assert session.get(LintRun, queued.id).status == "completed"


def test_terminal_lint_worker_failure_marks_run_failed(monkeypatch):
    session_factory = make_session_factory()
    queue = JobQueueService()
    worker = OneShotWorker(job_queue=queue)

    def fail_lint(*_args, **_kwargs):
        raise RuntimeError("simulated lint failure")

    monkeypatch.setattr(LintService, "execute_queued_run", fail_lint)
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        queued = LintService(job_queue=queue).enqueue_run(
            session,
            workspace.id,
            LintRunCreateRequest(),
            actor_kind="human",
            actor_id="test-user",
        )
        job = session.scalar(select(Job).where(Job.job_type == "lint_tick"))
        job.retry_count = DEFAULT_JOB_MAX_ATTEMPTS - 1

    worker.dispatch_once_with_session_factory(
        session_factory,
        workspace_id=workspace.id,
        job_types={"lint_tick"},
    )

    with session_factory() as session:
        assert session.get(LintRun, queued.id).status == "failed"


def test_completed_lint_run_reexecution_is_successful_noop(session_factory):
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        run = LintRun(
            workspace_id=workspace.id,
            lint_scope={"kind": "workspace"},
            trigger_type="manual",
            status="completed",
            finding_count_by_severity={"warning": 2},
            started_at=datetime(2026, 7, 12, tzinfo=UTC),
            completed_at=datetime(2026, 7, 12, 0, 1, tzinfo=UTC),
        )
        session.add(run)
        session.flush()

        repeated = LintService().execute_queued_run(
            session,
            workspace_id=workspace.id,
            run_id=run.id,
            trigger_type="manual",
        )

    assert repeated.status == "completed"
    assert repeated.finding_count_by_severity == {"warning": 2}


def test_worker_dispatches_registered_media_install_reconciler():
    session_factory = make_session_factory()
    queue = JobQueueService()
    scheduled_for = datetime(2026, 7, 30, 1, 2, tzinfo=UTC)
    calls = []

    def sweep_expired(_session, *, workspace_id, now):
        calls.append((workspace_id, now))
        return MediaInstallReconcileResult(
            inspected_count=0, resumed_count=0, cleaned_count=0, deferred_count=0
        )

    with session_factory.begin() as session:
        workspace_id = seed_default_workspace(session).id
        queue.enqueue(
            session=session,
            workspace_id=workspace_id,
            job_type="media_install_reconcile",
            trigger_type="scheduled",
            idempotency_key="media-reconcile:test",
            target_ref={"scheduled_for": scheduled_for.isoformat()},
        )

    result = OneShotWorker(
        job_queue=queue,
        media_install_reconciler=SimpleNamespace(sweep_expired=sweep_expired),
    ).dispatch_once_with_session_factory(
        session_factory=session_factory,
        workspace_id=workspace_id,
        job_types={"media_install_reconcile"},
    )

    assert result.status == "completed"
    assert calls == [(workspace_id, scheduled_for)]


def test_worker_dispatches_bundle_expiration_job():
    session_factory = make_session_factory()
    queue = JobQueueService()
    now = datetime(2026, 5, 9, 16, 50, tzinfo=UTC)

    with session_factory.begin() as session:
        workspace_id = seed_default_workspace(session).id
        _add_expired_bundle(session, workspace_id, now)
        BundleExpirationService(job_queue=queue).enqueue_sweep(
            session=session, workspace_id=workspace_id, at=now
        )

    result = OneShotWorker(job_queue=queue).dispatch_once_with_session_factory(
        session_factory=session_factory, workspace_id=workspace_id
    )

    assert result.status == "completed"
    with session_factory() as session:
        assert session.scalar(select(AgentInputBundle.status)) == "expired"


def test_worker_rejects_bundle_sweep_with_foreign_workspace_target_ref():
    session_factory = make_session_factory()
    queue = JobQueueService()
    expiration_service = BundleExpirationService(job_queue=queue)
    worker = OneShotWorker(job_queue=queue)
    now = datetime(2026, 5, 16, 12, 0, tzinfo=UTC)

    with session_factory.begin() as session:
        own_workspace = seed_default_workspace(session)
        foreign_workspace = seed_default_workspace(session, slug="fix6-worker-foreign")
        sweep_job = expiration_service.enqueue_sweep(
            session=session,
            workspace_id=own_workspace.id,
            at=now,
        )
        sweep_job.target_ref = {
            **sweep_job.target_ref,
            "workspace_id": str(foreign_workspace.id),
        }
        result = worker.dispatch_once(
            session=session,
            workspace_id=own_workspace.id,
        )

    assert result.status == "failed"


@pytest.mark.parametrize(
    ("error", "manual_retryable"),
    [(ValueError("malformed job"), False), (RuntimeError("temporary"), True)],
)
def test_conversion_worker_error_kind_decides_manual_retry(error, manual_retryable):
    session_factory = make_session_factory()
    queue = JobQueueService()
    recorded: list[bool] = []

    def _fail(**_kwargs):
        raise error

    worker = OneShotWorker(job_queue=queue)
    worker.library_conversion_service = SimpleNamespace(
        durable_media_installer_factory=None,
        mark_attempt_running=lambda **_kwargs: True,
        execute_attempt=_fail,
        mark_terminal_failure=lambda **kwargs: recorded.append(
            kwargs["manual_retryable"]
        ),
    )
    with session_factory.begin() as session:
        workspace_id = seed_default_workspace(session).id
        queue.enqueue(
            session=session,
            workspace_id=workspace_id,
            job_type="library_conversion",
            trigger_type="manual",
            idempotency_key="conversion-failure-disposition",
            target_ref={
                "library_conversion_attempt_id": str(uuid4()),
                "execution_generation": 1,
            },
        )
    worker.dispatch_once_with_session_factory(
        session_factory,
        workspace_id=workspace_id,
        job_types={"library_conversion"},
    )

    assert recorded == [manual_retryable]


def test_mark_failed_isolated_rejects_foreign_workspace_job_without_mutation():
    session_factory = make_session_factory()
    queue = JobQueueService()
    worker = OneShotWorker(job_queue=queue)

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        foreign_workspace = seed_default_workspace(session, slug="worker-foreign")
        foreign_job = queue.enqueue(
            session=session,
            workspace_id=foreign_workspace.id,
            job_type="extraction",
            trigger_type="manual",
            idempotency_key="worker-foreign-failure-job",
        )
        foreign_job.status = "running"
        workspace_id = workspace.id
        foreign_job_id = foreign_job.id

    status = worker._mark_failed_isolated(
        session_factory=session_factory,
        workspace_id=workspace_id,
        job_id=foreign_job_id,
        error="forged cross-workspace failure",
        max_retries=0,
    )

    with session_factory() as session:
        stored_foreign_job = session.get(Job, foreign_job_id)

    assert status == "unknown"
    assert stored_foreign_job is not None
    assert stored_foreign_job.status == "running"
    assert stored_foreign_job.retry_count == 0
    assert stored_foreign_job.last_error is None


def test_two_phase_extraction_failure_persists_domain_failure_markers():
    session_factory = make_session_factory()
    queue = JobQueueService()
    worker = OneShotWorker(job_queue=queue)
    library_service = LibraryService(job_queue=queue)

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/two-phase-extract-fail",
            title="Two Phase Extract Fail",
            raw_storage_ref="missing://raw",
        )
        job_id = registration.extraction_job.id
        version_id = registration.version.id
        item_id = registration.library_item.id
        workspace_id = workspace.id

    first = worker.dispatch_once_with_session_factory(
        session_factory=session_factory,
        workspace_id=workspace_id,
        job_types={"extraction"},
    )

    with session_factory.begin() as session:
        interim_version = session.get(LibraryItemVersion, version_id)
        assert first.status == "queued"
        assert interim_version.processing_status != "failed"
        job = session.get(Job, job_id)
        job.retry_count = DEFAULT_JOB_MAX_ATTEMPTS - 1
        job.next_attempt_at = None

    worker.dispatch_once_with_session_factory(
        session_factory=session_factory,
        workspace_id=workspace_id,
        job_types={"extraction"},
    )

    with session_factory.begin() as session:
        stored_job = session.get(Job, job_id)
        version = session.get(LibraryItemVersion, version_id)
        source = session.get(LibraryItem, item_id)
        failed_audit = session.scalar(
            select(AuditEvent).where(AuditEvent.action == "library.extraction.failed")
        )

    assert stored_job.status == "failed"
    assert version.processing_status == "failed"
    assert source.lifecycle_status == "extract_failed"
    assert failed_audit is not None
    assert failed_audit.target_id == version_id


def test_two_phase_failure_marker_errors_do_not_mask_job_failure(monkeypatch):
    session_factory = make_session_factory()
    queue = JobQueueService()
    worker = OneShotWorker(job_queue=queue)
    library_service = LibraryService(job_queue=queue)

    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/marker-boom",
            title="Marker Boom",
            raw_storage_ref="missing://raw",
        )
        job_id = registration.extraction_job.id
        workspace_id = workspace.id
        registration.extraction_job.retry_count = DEFAULT_JOB_MAX_ATTEMPTS - 1

    marker_calls = []

    def _boom_marker(*args, **kwargs):
        marker_calls.append(kwargs)
        raise RuntimeError("simulated marker write failure")

    monkeypatch.setattr(worker.extraction_service, "mark_version_failed", _boom_marker)

    result = worker.dispatch_once_with_session_factory(
        session_factory=session_factory,
        workspace_id=workspace_id,
        job_types={"extraction"},
    )

    with session_factory.begin() as session:
        stored_job = session.get(Job, job_id)

    assert result is not None
    assert result.status == "failed"
    assert stored_job.status == "failed"
    assert "simulated marker write failure" not in stored_job.last_error
    assert len(marker_calls) == 1


def test_repository_maintenance_repairs_head_and_packs_without_sql_writer(
    tmp_path, monkeypatch
):
    database = tmp_path / "worker-business.db"
    engine = create_engine(f"sqlite+pysqlite:///{database}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    queue = JobQueueService()
    with session_factory.begin() as session:
        workspace_id = seed_default_workspace(session).id

    # Repository maintenance owns short SQL transactions around filesystem work.
    # A separate SQLite connection proves pack runs after releasing the writer.
    import sqlite3

    from backend.app.container import ServiceRegistry
    from backend.context_versions.adapters.git_libgit2 import GitSnapshotStore
    from backend.context_versions.application import ContextVersionWriter
    from backend.context_versions.domain import ContentPayload
    from backend.models.context import ContextPage, ContextPageVersion

    git = GitSnapshotStore(tmp_path / "repositories")
    page_id, version_id = uuid4(), uuid4()
    now = datetime(2026, 11, 9, tzinfo=UTC)
    oid = git.commit(
        workspace_id=workspace_id,
        page_id=page_id,
        version_id=version_id,
        created_at=now,
        payload=ContentPayload(b"durable body"),
        parents=[],
    )
    failed_oid = git.commit(
        workspace_id=workspace_id,
        page_id=page_id,
        version_id=uuid4(),
        created_at=now,
        payload=ContentPayload(b"rolled back candidate"),
        parents=[oid],
    )
    git.set_head(workspace_id, page_id, failed_oid)
    with session_factory.begin() as session:
        page = ContextPage(
            id=page_id,
            workspace_id=workspace_id,
            slug="maintenance",
            title="Stored",
        )
        session.add(page)
        session.flush()
        session.add(
            ContextPageVersion(
                id=version_id,
                workspace_id=workspace_id,
                page_id=page_id,
                body_md="durable body",
                content_hash="hash",
                actor_type="human",
                created_by_actor_kind="human",
                created_by_actor_id="worker-test",
                version_status="published_snapshot",
                commit_oid=oid,
                content_byte_size=len(b"durable body"),
            )
        )
        session.flush()
        page.current_published_version_id = version_id
        maintenance_job = queue.enqueue(
            session=session,
            workspace_id=workspace_id,
            job_type="context_repository_maintenance",
            trigger_type="scheduled",
            idempotency_key="context-maintenance:business-success",
            target_ref={},
        )
        maintenance_job_id = maintenance_job.id
    real_pack = git.pack
    packed = []

    def pack_without_sql_writer(target_workspace_id, roots):
        with sqlite3.connect(database, timeout=0) as probe:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
        packed.append(target_workspace_id)
        return real_pack(target_workspace_id, roots)

    monkeypatch.setattr(git, "pack", pack_without_sql_writer)
    services = ServiceRegistry()
    services.context_media_session_for = lambda _workspace_id: session_factory
    services.__dict__["context_storage"] = (
        git,
        ContextVersionWriter(reader=git, writer=git),
    )
    # Injected sessionmakers need the same storage binding as the default
    # application factory, otherwise the periodic precheck silently skips Git.
    from backend.app.context_version_storage import bind_context_storage
    from backend.worker.periodic import _context_repository_probe

    bind_context_storage(services, session_factory)
    with session_factory() as probe_session:
        assert _context_repository_probe(
            probe_session, workspace_id=workspace_id, now=now
        )

    maintenance_worker = OneShotWorker(job_queue=queue, services=services)
    maintained = maintenance_worker.dispatch_once_with_session_factory(
        session_factory=session_factory,
        workspace_id=workspace_id,
        job_types={"context_repository_maintenance"},
    )
    assert maintained is not None and maintained.status == "completed"
    assert packed == [workspace_id]
    assert git.list_heads(workspace_id) == {page_id: oid}
    assert git.inspect(workspace_id).pack_count == 1
    with session_factory() as session:
        assert session.get(Job, maintenance_job_id).status == "completed"
        assert session.get(ContextPageVersion, version_id).body_md == "durable body"


def test_complete_commit_failure_preserves_business_writes(monkeypatch):
    session_factory = make_session_factory()
    worker = OneShotWorker()
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = worker.library_service.register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/biz-h-4-phase2-boom",
            title="BIZ-H-4 Phase2 Boom",
            raw_text="durable body",
        )

    def _boom_complete(*args, **kwargs):
        raise RuntimeError("simulated status-update commit failure")

    monkeypatch.setattr(worker.job_queue, "complete", _boom_complete)
    result = worker.dispatch_once_with_session_factory(
        session_factory, workspace_id=workspace.id, job_types={"extraction"}
    )

    assert result.status == "completed_pending_status"
    with session_factory() as session:
        artifact = session.scalar(select(LibraryArtifact))
        assert artifact.conversion_detail.index_text == "durable body"
        assert session.get(Job, registration.extraction_job.id).status == "running"


def _stale_workspace_jobs(session_factory):
    with session_factory.begin() as session:
        first = seed_default_workspace(session)
        second = Workspace(slug="second", title="Second", name="Second")
        session.add(second)
        session.flush()
        jobs = [
            Job(
                workspace_id=workspace_id,
                job_type="extraction",
                trigger_type="manual",
                status="running",
                started_at=datetime.now(UTC) - timedelta(seconds=1200),
            )
            for workspace_id in sorted((first.id, second.id))
        ]
        session.add_all(jobs)
    return jobs


def test_reclaim_stale_jobs_fans_out_and_reclaims_every_workspace():
    factory = make_session_factory()
    first, second = _stale_workspace_jobs(factory)

    assert OneShotWorker().reclaim_stale_jobs_with_session_factory(factory, 600) == 2
    with factory() as session:
        assert session.get(Job, first.id).status == "queued"
        assert session.get(Job, second.id).status == "queued"


def test_reclaim_unreachable_workspace_does_not_abort_the_rest_of_the_sweep(
    monkeypatch,
):
    factory = make_session_factory()
    worker = OneShotWorker()
    # The roster is ordered by ID. Fail the first workspace so an early exit fails.
    broken, healthy = _stale_workspace_jobs(factory)
    real_reclaim = worker.job_queue.reclaim_stale_jobs

    def reclaim(*, workspace_id, **kwargs):
        if workspace_id == broken.workspace_id:
            raise RuntimeError("workspace unavailable")
        return real_reclaim(workspace_id=workspace_id, **kwargs)

    monkeypatch.setattr(worker.job_queue, "reclaim_stale_jobs", reclaim)
    result = worker.recover_initial_stale_jobs_with_session_factory(factory, 600)
    assert result.failed_workspace_ids == (broken.workspace_id,)
    assert result.reclaimed_count == 1
    with factory() as session:
        assert session.get(Job, broken.id).status == "running"
        assert session.get(Job, healthy.id).status == "queued"


def _claim_worker():
    provider = DatabaseProvider(None, session_factory=make_session_factory())
    return OneShotWorker(database_provider=provider), provider.control_session_factory()


def test_round_robin_claim_does_not_starve_a_workspace_behind_a_continuously_busy_one():
    worker, factory = _claim_worker()
    with factory.begin() as session:
        busy = seed_default_workspace(session)
        quiet = Workspace(slug="quiet", title="Quiet", name="Quiet")
        session.add(quiet)
        session.flush()
        for _ in range(2):
            worker.job_queue.enqueue(session, busy.id, "probe", "manual")
        quiet_job = worker.job_queue.enqueue(session, quiet.id, "probe", "manual")

    worker._rr_cursor_workspace_id = busy.id
    claimed_job_ids = [
        worker._claim_via_round_robin(
            control_session_factory=factory, job_types=None
        ).id
        for _ in range(2)
    ]
    assert quiet_job.id in claimed_job_ids


def test_hint_causes_hinted_workspace_claimed_before_an_unhinted_one():
    worker, factory = _claim_worker()
    with factory.begin() as session:
        hinted = seed_default_workspace(session)
        other = Workspace(slug="other", title="Other", name="Other")
        session.add(other)
        session.flush()
        worker.job_queue.enqueue(session, other.id, "probe", "manual")
        hinted_job = worker.job_queue.enqueue(session, hinted.id, "probe", "manual")

    with factory.begin() as session:
        session.delete(session.get(WorkspaceJobHint, other.id))
    worker._rr_cursor_workspace_id = other.id
    result = worker.dispatch_once_with_session_factory(factory)
    assert result.job_id == hinted_job.id


def test_stale_hint_is_cleared_without_spinning():
    worker, factory = _claim_worker()
    with factory.begin() as session:
        workspace = seed_default_workspace(session)
    record_workspace_job_hint(worker._database_provider, workspace.id)

    assert worker._claim_via_hint(factory, job_types=None) is None
    with factory() as session:
        assert session.get(WorkspaceJobHint, workspace.id) is None


def test_bypass_hint_skips_the_hint_fast_path_entirely():
    worker, factory = _claim_worker()
    with factory.begin() as session:
        workspace = seed_default_workspace(session)
        job = worker.job_queue.enqueue(session, workspace.id, "probe", "manual")

    result = worker.dispatch_once_with_session_factory(factory, bypass_hint=True)
    assert result.job_id == job.id
    with factory() as session:
        assert session.get(WorkspaceJobHint, workspace.id) is not None


def _worker_extraction(tmp_path):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker.db'}"
    _prepare_database(database_url)
    factory = make_session_factory_from_settings(Settings(database_url=database_url))
    with factory.begin() as session:
        workspace = seed_default_workspace(session)
        registration = LibraryService().register_library_item(
            session=session,
            workspace_id=workspace.id,
            canonical_uri="https://example.com/worker-reclaim",
            title="Worker Reclaim",
            raw_text="worker reclaim body",
        )
    return database_url, factory, workspace.id, registration.extraction_job.id


def _run_extraction(database_url):
    result = CliRunner().invoke(
        worker_cli,
        [
            "run",
            "--db",
            database_url,
            "--job-type",
            "extraction",
            "--max-jobs",
            "1",
            "--poll-interval-seconds",
            "0",
        ],
    )
    assert result.exit_code == 0, result.output
    return [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]


def test_worker_run_cli_reclaims_stale_job_before_dispatch(tmp_path):
    database_url, factory, workspace_id, job_id = _worker_extraction(tmp_path)
    with factory.begin() as session:
        claimed = JobQueueService().claim_next(
            session=session, workspace_id=workspace_id, job_types={"extraction"}
        )
        claimed.started_at = datetime.now(UTC) - timedelta(seconds=1200)

    (payload,) = _run_extraction(database_url)
    assert payload["job_id"] == str(job_id)
    assert payload["status"] == "completed"
    with factory() as session:
        assert session.get(Job, job_id).retry_count == 1


def test_worker_run_cli_survives_transient_dispatch_error(tmp_path, monkeypatch):
    database_url, _, _, _ = _worker_extraction(tmp_path)
    real_dispatch = OneShotWorker.dispatch_once_with_session_factory

    def _flaky_dispatch(self, **kwargs):
        monkeypatch.setattr(
            OneShotWorker, "dispatch_once_with_session_factory", real_dispatch
        )
        raise OperationalError("SELECT 1", {}, RuntimeError("db restart"))

    monkeypatch.setattr(
        OneShotWorker, "dispatch_once_with_session_factory", _flaky_dispatch
    )
    sleeps = []
    monkeypatch.setattr(worker_entry.time, "sleep", sleeps.append)

    payloads = _run_extraction(database_url)
    assert payloads[0]["status"] == "error"
    assert payloads[-1]["status"] == "completed"
    assert sleeps and sleeps[0] > 0


def test_worker_terminal_reclaim_marks_lint_run_failed():
    factory = make_session_factory()
    worker = OneShotWorker()
    with factory.begin() as session:
        workspace = seed_default_workspace(session)
        run = LintService(job_queue=worker.job_queue).enqueue_run(
            session,
            workspace.id,
            LintRunCreateRequest(),
            actor_kind="human",
            actor_id="test-user",
        )
        job = worker.job_queue.claim_next(
            session=session, workspace_id=workspace.id, job_types={"lint_tick"}
        )
        job.started_at = datetime.now(UTC) - timedelta(seconds=1200)
        job.retry_count = DEFAULT_JOB_MAX_ATTEMPTS - 1

    worker.reclaim_stale_jobs_with_session_factory(factory, 600)
    with factory() as session:
        stored_run = session.get(LintRun, run.id)
        assert stored_run.status == "failed"
        assert stored_run.completed_at is not None


def _mail_worker(tmp_path, monkeypatch):
    database_url = f"sqlite+pysqlite:///{tmp_path / 'worker-mail.db'}"
    monkeypatch.setenv("DTXWIKI_PUBLIC_BASE_URL", "https://wiki.example.com")
    monkeypatch.setenv("DTXWIKI_MAIL_PROVIDER", "smtp")
    monkeypatch.setenv("DTXWIKI_MAIL_FROM_ADDRESS", "wiki@example.com")
    monkeypatch.setenv("DTXWIKI_SMTP_HOST", "smtp.example.com")
    settings = Settings(database_url=database_url)
    _prepare_database(database_url)
    session_factory = make_session_factory_from_settings(settings)
    with session_factory.begin() as session:
        user = User(
            email="run-once-mail@example.com",
            password_hash=CredentialHasher().hash_password("original-password"),
            display_name="Run once mail",
            status="active",
            email_verified_at=datetime.now(UTC),
        )
        session.add(user)
        session.flush()
        user_id = user.id

    sent: list[OutboundMail] = []
    monkeypatch.setattr(
        SMTPMailProvider, "send", lambda _self, message: sent.append(message)
    )
    return database_url, session_factory, user_id, sent


def _queue_mail(session_factory, user_id):
    with session_factory.begin() as session:
        outbox = EmailOutbox(
            recipient_user_id=user_id,
            recipient_email="run-once-mail@example.com",
            message_kind="password_changed",
            status="queued",
        )
        session.add(outbox)
        session.flush()
        return outbox.id


def test_worker_run_once_sweeps_the_email_outbox(tmp_path, monkeypatch):
    database_url, factory, user_id, sent = _mail_worker(tmp_path, monkeypatch)
    outbox_id = _queue_mail(factory, user_id)
    result = CliRunner().invoke(
        worker_cli,
        ["run-once", "--db", database_url, "--skip-bootstrap"],
    )

    assert result.exit_code == 0, result.output
    assert len(sent) == 1
    with factory() as session:
        assert session.get(EmailOutbox, outbox_id).status == "sent"


def test_worker_run_loop_sweeps_the_email_outbox_each_iteration(tmp_path, monkeypatch):
    database_url, factory, user_id, sent = _mail_worker(tmp_path, monkeypatch)
    monkeypatch.setattr(worker_entry, "_EMAIL_SWEEP_MIN_INTERVAL_SECONDS", 0.0)
    outbox_ids: list[UUID] = []

    # Queue after startup so only the in-loop sweep can deliver it.
    def _queue_on_first_idle(_seconds: float) -> None:
        if not outbox_ids:
            outbox_ids.append(_queue_mail(factory, user_id))

    monkeypatch.setattr(worker_entry.time, "sleep", _queue_on_first_idle)
    result = CliRunner().invoke(
        worker_cli,
        [
            "run",
            "--db",
            database_url,
            "--skip-bootstrap",
            "--idle-exit-after",
            "2",
            "--poll-interval-seconds",
            "0",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(sent) == 1
    with factory() as session:
        assert session.get(EmailOutbox, outbox_ids[0]).status == "sent"
