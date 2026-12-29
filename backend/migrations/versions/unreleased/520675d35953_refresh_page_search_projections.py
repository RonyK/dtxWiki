"""Refresh what search stores of every Context page.

Revision ID: 520675d35953
Revises: b2574b6ec240
Create Date: 2026-12-29 15:44:32.904100
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from alembic import op

revision = "520675d35953"
down_revision = "b2574b6ec240"
branch_labels = None
depends_on = None

# Read by backend.app.bootstrap, which rebuilds the search rows and removes it.
_STALE_KEY = "search_projections_stale"
_JOB_KEY_PREFIX = "page-properties:"

_metadata = sa.table("app_metadata", sa.column("key"), sa.column("value"))
_workspace = sa.table("workspace", sa.column("id", sa.Uuid()))
_page = sa.table(
    "context_page", sa.column("id", sa.Uuid()), sa.column("workspace_id", sa.Uuid())
)
_job = sa.table(
    "job",
    sa.column("id", sa.Uuid()),
    sa.column("workspace_id", sa.Uuid()),
    sa.column("created_at", sa.DateTime(timezone=True)),
    sa.column("updated_at", sa.DateTime(timezone=True)),
    sa.column("next_attempt_at", sa.DateTime(timezone=True)),
    sa.column("job_type", sa.Text()),
    sa.column("trigger_type", sa.Text()),
    sa.column("status", sa.Text()),
    sa.column("progress", sa.Integer()),
    sa.column("retry_count", sa.Integer()),
    sa.column("target_ref", sa.JSON()),
    sa.column("idempotency_key", sa.Text()),
)


def upgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(sa.select(_workspace.c.id).limit(1)) is None:
        return  # a new database
    connection.execute(_metadata.insert().values(key=_STALE_KEY, value="1"))
    # An upgrade from before 0.3.1 has queued every page already.
    queued = {
        UUID(target["id"])
        for target in connection.scalars(
            sa.select(_job.c.target_ref).where(
                _job.c.job_type == "embed", _job.c.status == "queued"
            )
        )
        if target.get("kind") == "context_page"
    }
    now = datetime.now(UTC)
    jobs = [
        {
            "id": uuid4(),
            "workspace_id": page.workspace_id,
            "created_at": now,
            "updated_at": now,
            "next_attempt_at": now,
            "job_type": "embed",
            "trigger_type": "migration",
            "status": "queued",
            "progress": 0,
            "retry_count": 0,
            "target_ref": {"kind": "context_page", "id": str(page.id)},
            "idempotency_key": f"{_JOB_KEY_PREFIX}{page.id}",
        }
        for page in connection.execute(sa.select(_page.c.id, _page.c.workspace_id))
        if page.id not in queued
    ]
    if jobs:
        connection.execute(_job.insert(), jobs)


def downgrade() -> None:
    op.execute(_metadata.delete().where(_metadata.c.key == _STALE_KEY))
    op.execute(
        _job.delete().where(
            _job.c.job_type == "embed",
            _job.c.idempotency_key.startswith(_JOB_KEY_PREFIX),
        )
    )
