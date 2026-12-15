"""R01、R07、R11、R29 初始共享目录。"""

from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None


def upgrade() -> None:
    """仅适用于本版无内嵌分号的静态 DDL。"""
    for statement in Path(__file__).with_name("0001.sql").read_text(encoding="utf-8").split(";"):
        if statement.strip():
            op.execute(statement.strip())


def downgrade() -> None:
    raise RuntimeError("初始版本不可无损降级，请使用迁移前备份恢复")
