"""The orphan-sweep job is seeded per workspace, dispatched by its registered
handler, and reports its retention setting correctly.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker

from backend.app.container import DatabaseProvider
from backend.app.settings import Settings
from backend.context_media.adapters.sqlalchemy import SqlAlchemyContextMediaRepository
from backend.models.base import Base
from backend.models.context_media import ContextMediaAsset
from backend.models.job import Job
from backend.models.workspace import Workspace
from backend.scripts.seed_dev import seed_default_workspace
from backend.services.context.media_orphan_sweep import (
    ContextMediaOrphanSweepService,
    OrphanSweepResult,
)
from backend.services.context.media_policy import ContextMediaPolicy
from backend.services.jobs.job_queue import JobQueueService
from backend.services.jobs.periodic_job_keys import periodic_key_end
from backend.worker.runtime import OneShotWorker
from backend.worker.tick import seed_due_jobs


@pytest.mark.parametrize(("hours", "interval"), [(168, 24), (2, 2)])
def test_orphan_sweep_is_seeded_on_the_interval_schedule_not_per_minute(
    session_factory, hours, interval
):
    now = datetime(2026, 8, 29, tzinfo=UTC)
    settings = Settings(context_media_orphan_retention_hours=hours)
    with session_factory.begin() as session:
        seeded = seed_due_jobs(session, settings, now=now)
    (job,) = [j for j in seeded if j.job_type == "context_media_orphan_sweep"]
    assert periodic_key_end(job.job_type, job.idempotency_key) == now + timedelta(
        hours=interval
    )


def test_same_bucket_policy_revision_and_disabled_server_override(session_factory):
    settings = Settings(context_media_orphan_retention_hours=0)
    now = datetime(2026, 10, 19, 0, 0, tzinfo=UTC)
    with session_factory.begin() as session:
        workspace = seed_default_workspace(session)
        workspace.context_media_policy = {"orphan_retention_hours": 168}
        workspace_id = workspace.id
    with session_factory.begin() as session:
        first = seed_due_jobs(session, settings, now=now)
        assert (
            len([j for j in first if j.job_type == "context_media_orphan_sweep"]) == 1
        )
        session.get(Workspace, workspace_id).context_media_policy = {
            "orphan_retention_hours": 72
        }
    with session_factory.begin() as session:
        second = seed_due_jobs(session, settings, now=now)
        orphan = [j for j in second if j.job_type == "context_media_orphan_sweep"]
        assert len(orphan) == 1
        assert orphan[0].idempotency_key.endswith(ContextMediaPolicy(72, 0).revision)
    with session_factory.begin() as session:
        assert not seed_due_jobs(session, settings, now=now)


def test_split_worker_resolves_latest_control_policy_before_workspace_transaction(
    tmp_path, monkeypatch
):
    control_engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'control.db'}")
    workspace_engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'workspace.db'}")
    Base.metadata.create_all(control_engine)
    Base.metadata.create_all(workspace_engine)
    control = sessionmaker(control_engine, expire_on_commit=False)
    workspace = sessionmaker(workspace_engine, expire_on_commit=False)
    with control.begin() as session:
        ws = seed_default_workspace(session)
        workspace_id = ws.id
        ws.context_media_policy = {"orphan_retention_hours": 168}
    with workspace.begin() as session:
        session.add(
            Workspace(
                id=workspace_id,
                slug="shard",
                title="Shard",
                name="Shard",
                context_media_policy={"orphan_retention_hours": 1},
            )
        )

    class SplitProvider(DatabaseProvider):
        def session_for(self, workspace_id):
            return workspace

    provider = SplitProvider(None, session_factory=control)
    calls = []

    class Sweep:
        def sweep(self, session, *, workspace_id, retention_hours, now):
            assert session.get_bind() is workspace_engine
            calls.append((retention_hours, now))
            return OrphanSweepResult(0, 0, 0, now)

    worker = OneShotWorker(
        database_provider=provider,
        settings=Settings(context_media_orphan_retention_hours=0),
        context_media_orphan_sweep_service=Sweep(),
    )
    run_at = datetime(2026, 10, 19, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return run_at

    monkeypatch.setattr("backend.worker.runtime.datetime", FrozenDatetime)

    from backend.worker.entry import _seed_due_jobs

    _seed_due_jobs(provider, Settings(context_media_orphan_retention_hours=0))
    with workspace.begin() as session:
        scheduled = session.scalars(
            select(Job).where(Job.job_type == "context_media_orphan_sweep")
        ).all()
        assert len(scheduled) == 1
        assert scheduled[0].idempotency_key.endswith(
            ContextMediaPolicy(168, 0).revision
        )
        scheduled[0].target_ref = {
            "scheduled_for": "2000-01-01T00:00:00+00:00",
            "retention_hours": 1,
        }
    with control.begin() as session:
        session.get(Workspace, workspace_id).context_media_policy = {
            "orphan_retention_hours": 336
        }
    result = worker.dispatch_once_with_session_factory(
        workspace,
        workspace_id=workspace_id,
        job_types={"context_media_orphan_sweep"},
    )
    assert result.status == "completed", result
    assert calls == [(336, run_at)]


def test_real_sweeps_keep_three_workspace_policies_separate(page_service, monkeypatch):
    from backend.tests.integration.test_context_media_attachments_api import _seed_asset

    session_factory = page_service.session_factory
    run_at = datetime(2026, 10, 19, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return run_at

    monkeypatch.setattr("backend.worker.runtime.datetime", FrozenDatetime)
    ids = []
    with session_factory.begin() as session:
        first = seed_default_workspace(session)
        first.context_media_policy = {"orphan_retention_hours": 168}
        ids.append(first.id)
        for hours in (0, 72):
            workspace = Workspace(
                id=uuid4(),
                slug=f"retention-{hours}",
                title=f"Retention {hours}",
                name=f"Retention {hours}",
                context_media_policy={"orphan_retention_hours": hours},
            )
            session.add(workspace)
            ids.append(workspace.id)
    seeded = [
        _seed_asset(page_service, workspace_id, created_by_actor_id=str(uuid4()))
        for workspace_id in ids
    ]
    with session_factory.begin() as session:
        session.execute(
            update(ContextMediaAsset).values(created_at=run_at - timedelta(days=4))
        )
        for workspace_id in ids:
            JobQueueService().enqueue(
                session=session,
                workspace_id=workspace_id,
                job_type="context_media_orphan_sweep",
                trigger_type="scheduled",
                idempotency_key="same-key-different-workspace",
                target_ref={"scheduled_for": "2000-01-01T00:00:00+00:00"},
            )
    worker = OneShotWorker(
        settings=Settings(context_media_orphan_retention_hours=0),
        context_media_orphan_sweep_service=ContextMediaOrphanSweepService(
            SqlAlchemyContextMediaRepository
        ),
    )
    for workspace_id, reclaimed in zip(ids, (0, 0, 1), strict=True):
        result = worker.dispatch_once_with_session_factory(
            session_factory,
            workspace_id=workspace_id,
            job_types={"context_media_orphan_sweep"},
        )
        assert result.status == "completed"
        assert result.detail["reclaimed_count"] == reclaimed
        assert result.detail["drained_count"] == reclaimed
    with session_factory() as session:
        for workspace_id, asset, exists in zip(
            ids, seeded, (True, True, False), strict=True
        ):
            assert (
                session.get(ContextMediaAsset, (workspace_id, UUID(asset["asset_id"])))
                is not None
            ) is exists
