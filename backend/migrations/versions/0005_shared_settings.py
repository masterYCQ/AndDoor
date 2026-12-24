"""R21 共享业务设置与独立乐观锁版本。"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"


def upgrade() -> None:
    settings = op.create_table(
        "shared_settings",
        sa.Column("key", sa.String(32), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.CheckConstraint("version > 0", name="ck_shared_settings_version"),
    )
    op.bulk_insert(settings, [{"key": "site", "version": 1, "payload": "{}"}])


def downgrade() -> None:
    raise RuntimeError("回退会丢失全局设置，请使用升级前保护性备份")
