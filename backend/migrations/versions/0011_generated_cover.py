"""网站共享艺术封面配置，空值表示按当前网站信息自动生成。"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"


def upgrade() -> None:
    op.add_column("websites", sa.Column("cover", sa.String(512), nullable=True))


def downgrade() -> None:
    raise RuntimeError("禁止丢弃封面与锁定配置，请从升级前备份回退")
