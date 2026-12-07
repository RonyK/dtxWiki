"""Remove the obsolete workspace scope from personal LLM connections.

Revision ID: 4e7b7717f77a
Revises: 916a6162b789
Create Date: 2026-12-07 21:12:45.046961
"""

import sqlalchemy as sa
from alembic import context, op

revision = "4e7b7717f77a"
down_revision = "916a6162b789"
branch_labels = None
depends_on = None

_TABLE = "user_llm_connection"
_COLUMN = "workspace_ids"


def upgrade() -> None:
    if context.is_offline_mode():
        op.drop_column(_TABLE, _COLUMN)
        return
    columns = sa.inspect(op.get_bind()).get_columns(_TABLE)
    # Some development databases ran the original revision without this column.
    if any(column["name"] == _COLUMN for column in columns):
        op.drop_column(_TABLE, _COLUMN)


def downgrade() -> None:
    # Removed selections cannot be recovered. Empty scopes grant no access
    # until the older application has an explicit selection again.
    op.add_column(
        _TABLE, sa.Column(_COLUMN, sa.JSON(), nullable=False, server_default="[]")
    )
    with op.batch_alter_table(_TABLE) as batch:
        batch.alter_column(_COLUMN, existing_type=sa.JSON(), server_default=None)
