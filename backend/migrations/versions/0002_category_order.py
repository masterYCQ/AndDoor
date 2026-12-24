"""R11 共享分类顺序，旧分类同位时保留原 ID 顺序。"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    op.add_column(
        "categories", sa.Column("position", sa.Integer, nullable=False, server_default="0")
    )


def downgrade() -> None:
    # 降级仅丢弃自定义顺序，不删除分类和网站。
    op.drop_column("categories", "position")
