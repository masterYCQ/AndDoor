"""任务执行日志以任务版本排序，历史任务不补造状态变化。"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"


def upgrade() -> None:
    op.create_table(
        "task_events",
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id"), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("occurred_at", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("succeeded", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
        sa.CheckConstraint("version > 0 AND succeeded >= 0 AND failed >= 0"),
    )


def downgrade() -> None:
    raise RuntimeError("禁止丢弃执行日志，请从升级前保护性备份回退")
