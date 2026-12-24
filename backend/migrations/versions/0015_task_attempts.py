"""记录目录任务条目的执行次数，供自动重试上限核对。"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade() -> None:
    op.add_column(
        "task_items",
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    raise RuntimeError("任务执行次数不能丢弃，请从升级前保护性备份回退")
