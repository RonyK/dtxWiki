"""Add the theme a workspace draws a plugin's diagrams in.

Revision ID: b2574b6ec240
Revises: 07e771bac1ce
Create Date: 2026-12-26 11:17:09.781701
"""

import sqlalchemy as sa
from alembic import op

revision = "b2574b6ec240"
down_revision = "07e771bac1ce"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workspace_web_plugin", sa.Column("theme_id", sa.Text()))


def downgrade() -> None:
    op.drop_column("workspace_web_plugin", "theme_id")
