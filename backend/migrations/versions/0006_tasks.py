"""R30 持久任务及分项检查点。"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"


def upgrade() -> None:
    op.create_table(
        "tasks",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("started_at", sa.String(32)),
        sa.Column("ended_at", sa.String(32)),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("succeeded", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "total > 0 AND succeeded >= 0 AND failed >= 0 AND succeeded + failed <= total"
        ),
    )
    op.create_index("ix_tasks_status_id", "tasks", ["status", "id"])
    op.create_table(
        "task_items",
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id"), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column("operation_id", sa.String(36), nullable=False, unique=True),
        sa.Column("site_id", sa.String(36), nullable=False),
        sa.Column("site_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("message", sa.String(160), nullable=False),
        sa.Column("finished_at", sa.String(32)),
    )
    op.create_index("ix_task_items_next", "task_items", ["task_id", "status", "position"])


def downgrade() -> None:
    raise RuntimeError("任务检查点不能丢弃，请使用升级前备份")
