"""R31/R27 运行期服务状态：日志策略、当前主存储与文件清理配置。"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade() -> None:
    op.create_table(
        "service_state",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.CheckConstraint("version > 0", name="ck_service_state_version"),
    )


def downgrade() -> None:
    raise RuntimeError("回退会丢失运行期服务状态，请使用升级前保护性备份")
