"""R07、R15 保留到期标识与匿名小时统计。"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"


def upgrade() -> None:
    op.create_table("expired_sites", sa.Column("id", sa.String(36), primary_key=True))
    op.create_table(
        "archived_visits",
        sa.Column("site_id", sa.String(36), sa.ForeignKey("expired_sites.id"), primary_key=True),
        sa.Column("hour", sa.String(32), primary_key=True),
        sa.Column("visits", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        "cleanup_state",
        sa.Column("schedule", sa.String(32), primary_key=True),
        sa.Column("scheduled_at", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("processed", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    raise RuntimeError("回退会丢失历史聚合，须使用升级前备份")
