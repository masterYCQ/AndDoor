"""后台导入仅保留待执行及失败项所需的输入。"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"


def upgrade() -> None:
    op.add_column("task_items", sa.Column("payload", sa.Text(), nullable=True))


def downgrade() -> None:
    raise RuntimeError("请使用升级前备份，避免丢失未完成的导入任务")
