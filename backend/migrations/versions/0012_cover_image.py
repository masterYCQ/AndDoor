"""手动封面独立于自动生成配置，恢复默认时解除图片引用。"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"


def upgrade() -> None:
    op.add_column("websites", sa.Column("cover_image", sa.String(64), nullable=True))
    op.add_column("websites", sa.Column("cover_source", sa.String(16), nullable=True))
    op.create_index("ix_websites_cover_image", "websites", ["cover_image"])


def downgrade() -> None:
    raise RuntimeError("禁止丢弃手动封面引用，请从升级前备份回退")
