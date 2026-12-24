"""R18、R24、R26 网站顺序、置顶、来源保护和小时访问聚合。"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    for name in ("position", "pinned", "visit_count"):
        op.add_column(
            "websites", sa.Column(name, sa.BigInteger(), nullable=False, server_default="0")
        )
    for name in ("updated_at", "last_visit", "icon"):
        op.add_column("websites", sa.Column(name, sa.Text(), nullable=False, server_default=""))
    # 历史字段来源不明确，宁可保留也不覆盖已有内容。
    for name in ("manual_name", "manual_description"):
        op.add_column("websites", sa.Column(name, sa.Integer(), nullable=False, server_default="1"))
    op.execute("UPDATE websites SET manual_description=0 WHERE description=''")
    op.create_index("ix_websites_category_order", "websites", ["category_id", "position", "id"])
    op.create_table(
        "hourly_visits",
        sa.Column("site_id", sa.String(36), sa.ForeignKey("websites.id"), primary_key=True),
        sa.Column("hour", sa.String(32), primary_key=True),
        sa.Column("visits", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("visits>=0", name="ck_hourly_visits_nonnegative"),
    )


def downgrade() -> None:
    raise RuntimeError("降级将丢失统计和手动来源，须从升级前备份恢复")
