"""Add web plugin installs and each workspace's choice of them.

Revision ID: a73ab6a2ef86
Revises: 4e7b7717f77a
Create Date: 2026-12-24 23:09:05.975975
"""

import sqlalchemy as sa
from alembic import op

revision = "a73ab6a2ef86"
down_revision = "4e7b7717f77a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "web_plugin",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("plugin_id", sa.Text(), nullable=False),
        sa.Column("always_on", sa.Boolean(), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=True),
        sa.Column("folder", sa.Text(), nullable=True),
        sa.Column("replaced_folder", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_web_plugin"),
        sa.UniqueConstraint("plugin_id", name="uq_web_plugin_plugin_id"),
    )
    op.create_table(
        "workspace_web_plugin",
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("plugin_id", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"],
            ["workspace.id"],
            name="fk_workspace_web_plugin_workspace_id",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "workspace_id", "plugin_id", name="pk_workspace_web_plugin"
        ),
    )


def downgrade() -> None:
    op.drop_table("workspace_web_plugin")
    op.drop_table("web_plugin")
