from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from backend.models.audit import AuditEvent
from backend.models.bundle import AgentInputBundle
from backend.models.job import Job
from backend.models.workspace import MCPClient
from backend.services.agent.bundle_expiration import BundleExpirationService
from backend.services.jobs.job_queue import JobQueueService


def test_bundle_expiration_sweep_expires_due_bundles_and_completes_job(session_factory):
    queue = JobQueueService()
    service = BundleExpirationService(job_queue=queue)
    now = datetime(2026, 5, 9, 16, 40, tzinfo=UTC)

    with session_factory.begin() as session:
        client = session.scalars(select(MCPClient)).one()
        workspace_id = client.workspace_id
        expired = _bundle(client, now - timedelta(seconds=1))
        active = _bundle(client, now + timedelta(seconds=60))
        session.add_all([expired, active])
        job = service.enqueue_sweep(session, workspace_id, at=now)
        claimed = queue.claim_next(session=session, workspace_id=workspace_id)
        result = service.sweep_expired(session, workspace_id, now, job=claimed)
        second = service.sweep_expired(session, workspace_id, now)

    with session_factory.begin() as session:
        expired = session.get(AgentInputBundle, expired.id)
        active = session.get(AgentInputBundle, active.id)
        job = session.get(Job, job.id)
        audits = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "bundle.expire")
        ).all()

    assert result.expired_count == 1
    assert result.inspected_count == 1
    assert second.expired_count == 0
    assert second.inspected_count == 0
    assert expired.status == "expired"
    assert expired.expiration_reason == "ttl_elapsed"
    assert expired.expired_at == now
    assert active.status == "generated"
    assert job.status == "completed"
    assert len(audits) == 1
    assert audits[0].target_id == expired.id


def test_bundle_expiration_enqueue_is_idempotent_per_minute_bucket(session_factory):
    service = BundleExpirationService()
    first_at = datetime(2026, 5, 9, 16, 42, 10, tzinfo=UTC)
    same_bucket_at = datetime(2026, 5, 9, 16, 42, 59, tzinfo=UTC)
    next_bucket_at = datetime(2026, 5, 9, 16, 43, tzinfo=UTC)

    with session_factory.begin() as session:
        workspace_id = session.scalars(select(MCPClient.workspace_id)).one()
        first = service.enqueue_sweep(session, workspace_id, first_at)
        same_bucket = service.enqueue_sweep(session, workspace_id, same_bucket_at)
        next_bucket = service.enqueue_sweep(session, workspace_id, next_bucket_at)

    with session_factory() as session:
        jobs = session.scalars(select(Job)).all()

    assert first.id == same_bucket.id
    assert first.id != next_bucket.id
    assert len(jobs) == 2
    assert {job.job_type for job in jobs} == {"bundle_expiration_sweep"}


def _bundle(client, valid_until) -> AgentInputBundle:
    return AgentInputBundle(
        workspace_id=client.workspace_id,
        client_id=client.id,
        task_intent="answer",
        token_budget=2048,
        ttl_seconds=3600,
        valid_until=valid_until,
    )
