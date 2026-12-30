"""Workspace retention persistence, owner boundary and optimistic concurrency."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.main import create_app
from backend.app.settings import Settings
from backend.context_media.adapters.sqlalchemy import SqlAlchemyContextMediaRepository
from backend.models.audit import AuditEvent
from backend.models.context_media import ContextMediaAsset
from backend.models.user import User
from backend.models.workspace import Workspace
from backend.services.context.media_orphan_sweep import ContextMediaOrphanSweepService
from backend.services.context.media_policy import MAX_ORPHAN_RETENTION_HOURS
from backend.services.jobs.job_queue import JobQueueService
from backend.tests.conftest import authenticate_test_client_in_workspace
from backend.tests.integration.test_context_media_attachments_api import _seed_asset
from backend.worker.runtime import OneShotWorker


def client_for(page_service, *, role="owner", hours=168):
    client = TestClient(
        create_app(
            settings=Settings(
                database_url="sqlite+pysqlite:///:memory:",
                session_secret="test-session-secret",
                context_media_orphan_retention_hours=hours,
            ),
            page_service=page_service,
        )
    )
    workspace_id = authenticate_test_client_in_workspace(
        client,
        page_service.session_factory,
        email=f"retention-{role}-{uuid4().hex}@example.com",
        workspace_slug="default",
        role=role,
    )
    return client, workspace_id


def card(client, workspace_id):
    response = client.get(f"/api/v1/workspaces/{workspace_id}/settings/policies")
    assert response.status_code == 200, response.text
    return response.json()["data"]["attachments"]


def save(client, workspace_id, revision, hours):
    return client.patch(
        f"/api/v1/workspaces/{workspace_id}/settings/policies/batch",
        json={
            "group": "attachments",
            "expected_revision": revision,
            "changes": {"orphan_retention_hours": hours},
        },
    )


def test_inheritance_override_restore_and_restart(page_service):
    client, workspace_id = client_for(page_service, hours=36)
    baseline = card(client, workspace_id)
    assert baseline["policy"]["source"] == "server"
    assert baseline["policy"]["orphan_retention_hours"] is None
    assert baseline["policy"]["effective_orphan_retention_hours"] == 36
    with page_service.session_factory() as session:
        assert session.get(Workspace, UUID(workspace_id)).context_media_policy == {}
    response = save(client, workspace_id, baseline["revision"], 36)
    assert response.status_code == 200, response.text
    updated = response.json()["data"]["attachments"]
    assert updated["policy"]["effective_orphan_retention_hours"] == 36
    assert updated["policy"]["source"] == "workspace"
    restarted, _ = client_for(page_service, hours=0)
    after_restart = card(restarted, workspace_id)
    assert after_restart["policy"]["effective_orphan_retention_hours"] == 36
    # A server default change participates in CAS even while overridden.
    assert after_restart["revision"] != updated["revision"]
    assert save(restarted, workspace_id, updated["revision"], 72).status_code == 409
    restored = save(restarted, workspace_id, after_restart["revision"], None)
    assert restored.status_code == 200
    assert (
        restored.json()["data"]["attachments"]["policy"][
            "effective_orphan_retention_hours"
        ]
        == 0
    )
    with page_service.session_factory() as session:
        assert session.get(Workspace, UUID(workspace_id)).context_media_policy == {}
        event = session.scalar(
            select(AuditEvent)
            .where(AuditEvent.action == "settings.policy.attachments.updated")
            .order_by(AuditEvent.created_at.desc())
        )
        assert event.payload["after"]["source"] == "server"


# Both bounds and a bool (an int subclass).
@pytest.mark.parametrize("bad", [-1, True, MAX_ORPHAN_RETENTION_HOURS + 1])
def test_invalid_values_do_not_change_policy(page_service, bad):
    client, workspace_id = client_for(page_service)
    baseline = card(client, workspace_id)
    response = save(client, workspace_id, baseline["revision"], bad)
    assert response.status_code == 422
    assert card(client, workspace_id) == baseline


def test_cas_and_legacy_bypass(page_service):
    client, workspace_id = client_for(page_service)
    baseline = card(client, workspace_id)
    assert save(client, workspace_id, baseline["revision"], 0).status_code == 200
    assert save(client, workspace_id, baseline["revision"], 72).status_code == 409
    legacy = client.patch(
        f"/api/v1/workspaces/{workspace_id}/settings/policies",
        json={"group": "attachments", "key": "orphan_retention_hours", "value": 72},
    )
    assert legacy.status_code == 422
    assert card(client, workspace_id)["policy"]["effective_orphan_retention_hours"] == 0
    response = client.get(
        f"/api/v1/workspaces/{workspace_id}/context/media/attachments"
    )
    assert (
        response.json()["data"]["retention_policy"]["revision"]
        == card(client, workspace_id)["revision"]
    )


def test_members_can_read_but_only_owner_can_save(page_service):
    # One owner-role guard: editor, the highest non-owner role, is its boundary.
    member, workspace_id = client_for(page_service, role="editor")
    baseline = card(member, workspace_id)
    assert save(member, workspace_id, baseline["revision"], 0).status_code == 403
    assert card(member, workspace_id) == baseline


def _seed_orphan(page_service, workspace_id, created_at):
    with page_service.session_factory() as session:
        actor_id = session.scalar(
            select(User.id).where(User.email.like("retention-owner-%"))
        )
    seeded = _seed_asset(page_service, workspace_id, created_by_actor_id=str(actor_id))
    with page_service.session_factory.begin() as session:
        asset = session.get(ContextMediaAsset, (workspace_id, UUID(seeded["asset_id"])))
        asset.created_at = created_at
    return seeded


def test_api_changes_apply_to_real_queued_sweeps_without_restarting_worker(
    page_service, monkeypatch
):
    client, workspace_id = client_for(page_service, hours=0)
    workspace_uuid = UUID(workspace_id)
    run_at = datetime(2026, 10, 19, tzinfo=UTC)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return run_at

    monkeypatch.setattr("backend.worker.runtime.datetime", FrozenDatetime)
    queue = JobQueueService()
    worker = OneShotWorker(
        settings=Settings(context_media_orphan_retention_hours=0),
        context_media_orphan_sweep_service=ContextMediaOrphanSweepService(
            SqlAlchemyContextMediaRepository
        ),
    )
    seeded = _seed_orphan(page_service, workspace_uuid, run_at - timedelta(days=4))
    for hours, reclaimed in ((168, 0), (0, 0), (72, 1)):
        # Queue first: old payload and enqueue time must never determine the cutoff.
        with page_service.session_factory.begin() as session:
            queue.enqueue(
                session=session,
                workspace_id=workspace_uuid,
                job_type="context_media_orphan_sweep",
                trigger_type="scheduled",
                idempotency_key=f"old-{hours}",
                target_ref={
                    "scheduled_for": "2000-01-01T00:00:00+00:00",
                    "retention_hours": 1,
                },
            )
        current = card(client, workspace_id)
        assert save(client, workspace_id, current["revision"], hours).status_code == 200
        result = worker.dispatch_once_with_session_factory(
            page_service.session_factory,
            workspace_id=workspace_uuid,
            job_types={"context_media_orphan_sweep"},
        )
        assert result.status == "completed", result
        assert result.detail["reclaimed_count"] == reclaimed
    with page_service.session_factory() as session:
        assert (
            session.get(ContextMediaAsset, (workspace_uuid, UUID(seeded["asset_id"])))
            is None
        )


def test_server_admin_without_membership_cannot_read_or_patch_policy(page_service):
    from backend.models.workspace import WorkspaceMembership
    from backend.tests.integration.test_context_media_orphan_api import (
        make_server_admin_client,
    )

    owner, workspace_id = client_for(page_service)
    baseline = card(owner, workspace_id)
    admin = make_server_admin_client(page_service, "policy-outsider-admin@example.com")
    with page_service.session_factory.begin() as session:
        user = session.scalar(
            select(User).where(User.email == "policy-outsider-admin@example.com")
        )
        membership = session.get(WorkspaceMembership, (user.id, UUID(workspace_id)))
        session.delete(membership)
    assert save(admin, workspace_id, baseline["revision"], 0).status_code in (403, 404)
    assert admin.get(
        f"/api/v1/workspaces/{workspace_id}/settings/policies"
    ).status_code in (403, 404)
    assert card(owner, workspace_id) == baseline


def test_sweep_keeps_starting_snapshot_when_policy_is_saved_mid_run(page_service):
    client, workspace_id = client_for(page_service)
    current = card(client, workspace_id)
    assert save(client, workspace_id, current["revision"], 72).status_code == 200
    seeded = _seed_orphan(
        page_service, UUID(workspace_id), datetime(2020, 1, 1, tzinfo=UTC)
    )
    real_sweep = ContextMediaOrphanSweepService(SqlAlchemyContextMediaRepository)

    class SaveAfterSnapshot:
        def sweep(self, session, *, workspace_id, retention_hours, now):
            assert retention_hours == 72
            current = card(client, str(workspace_id))
            assert (
                save(client, str(workspace_id), current["revision"], 0).status_code
                == 200
            )
            return real_sweep.sweep(
                session,
                workspace_id=workspace_id,
                retention_hours=retention_hours,
                now=now,
            )

    with page_service.session_factory.begin() as session:
        JobQueueService().enqueue(
            session=session,
            workspace_id=UUID(workspace_id),
            job_type="context_media_orphan_sweep",
            trigger_type="scheduled",
            idempotency_key="starting-policy-snapshot",
            target_ref={},
        )
    worker = OneShotWorker(
        settings=Settings(), context_media_orphan_sweep_service=SaveAfterSnapshot()
    )
    result = worker.dispatch_once_with_session_factory(
        page_service.session_factory,
        workspace_id=UUID(workspace_id),
        job_types={"context_media_orphan_sweep"},
    )
    assert result.status == "completed"
    assert result.detail["reclaimed_count"] == 1
    assert card(client, workspace_id)["policy"]["effective_orphan_retention_hours"] == 0
    with page_service.session_factory() as session:
        assert (
            session.get(
                ContextMediaAsset, (UUID(workspace_id), UUID(seeded["asset_id"]))
            )
            is None
        )
