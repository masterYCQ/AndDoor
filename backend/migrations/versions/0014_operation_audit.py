"""保存已经提交的共享目录操作摘要。"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.create_table(
        "operation_audit",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("occurred_at", sa.String(32), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("subject", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.String(36)),
        sa.Column("request_id", sa.String(36)),
        sa.Column("task_id", sa.String(36)),
    )
    op.create_index("ix_operation_audit_request_id", "operation_audit", ["request_id", "id"])
    op.create_index("ix_operation_audit_task_id", "operation_audit", ["task_id", "id"])
    op.create_index("ix_operation_audit_occurred_at", "operation_audit", ["occurred_at", "id"])


def downgrade() -> None:
    raise RuntimeError("禁止丢弃操作记录，请从升级前保护性备份回退")
