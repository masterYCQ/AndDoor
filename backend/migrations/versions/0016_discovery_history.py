"""R04 发现结果历史批次快照与逐条处理结果，不进入目录与逻辑备份。"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade() -> None:
    op.create_table(
        "discovery_batches",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False, unique=True),
        sa.Column("parent_id", sa.String(36)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("submitted", sa.Integer(), nullable=False),
        sa.Column("succeeded", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "total > 0 AND total <= 100 AND submitted >= 0 AND submitted <= total "
            "AND succeeded >= 0 AND failed >= 0 AND succeeded + failed <= submitted"
        ),
    )


def downgrade() -> None:
    raise RuntimeError("禁止丢弃发现结果历史，请从升级前保护性备份回退")
