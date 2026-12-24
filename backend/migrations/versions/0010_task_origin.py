"""保留历史任务，新增触发来源及创建日期筛选索引。"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"


def upgrade() -> None:
    """旧记录不能可靠追溯来源，统一标记为未记录。"""
    op.add_column(
        "tasks",
        sa.Column(
            "origin",
            sa.String(16),
            sa.CheckConstraint(
                "origin IN ('unknown','manual','scheduled','protection','upload','retry')"
            ),
            nullable=False,
            server_default="unknown",
        ),
    )
    op.create_index("ix_tasks_created_at", "tasks", ["created_at"])
    op.create_index("ix_tasks_origin_id", "tasks", ["origin", "id"])


def downgrade() -> None:
    raise RuntimeError("禁止丢弃任务来源，请从升级前备份回退")
