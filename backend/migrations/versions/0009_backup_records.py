"""备份管理信息独立于共享目录，恢复目录时保留本机锁定状态。"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade() -> None:
    op.create_table(
        "backup_records",
        sa.Column("task_id", sa.String(36), sa.ForeignKey("tasks.id"), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("locked", sa.Boolean(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("note", sa.String(500), nullable=False),
        sa.CheckConstraint("version > 0"),
    )


def downgrade() -> None:
    raise RuntimeError("禁止丢弃备份保护状态，请从升级前备份回退")
