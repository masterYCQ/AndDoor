"""R03 网站名称拼音检索键：写入时持久化全拼与首字母，并回填历史网站。"""

import sqlalchemy as sa
from alembic import op
from pypinyin import Style, lazy_pinyin

revision = "0018"
down_revision = "0017"
BATCH_SIZE = 500


def _search_keys(name: str) -> tuple[str, str]:
    """冻结迁移时的读音规则，避免后续运行期算法变化影响同一版本的升级结果。"""

    def convert(style: Style) -> str:
        parts = lazy_pinyin(name, style=style)
        return "".join(char.lower() for part in parts for char in part if char.isalnum())

    return convert(Style.NORMAL), convert(Style.FIRST_LETTER)


def upgrade() -> None:
    """新增两列并按现有名称回填；与运行时写入使用相同读音规则，保证迁移结果与新增、改名一致。"""
    op.add_column(
        "websites", sa.Column("pinyin", sa.Text(), nullable=False, server_default="")
    )
    op.add_column(
        "websites", sa.Column("initials", sa.Text(), nullable=False, server_default="")
    )
    bind = op.get_bind()
    websites = sa.table(
        "websites",
        sa.column("id", sa.String(36)),
        sa.column("name", sa.Text),
        sa.column("pinyin", sa.Text),
        sa.column("initials", sa.Text),
    )
    update = (
        websites.update()
        .where(websites.c.id == sa.bindparam("target_id"))
        .values(pinyin=sa.bindparam("pinyin_value"), initials=sa.bindparam("initials_value"))
    )
    # 先一次读取待回填的主键与名称，再分批更新，避免在遍历未结束的查询上修改同一张表。
    rows = bind.execute(sa.select(websites.c.id, websites.c.name)).fetchall()
    for start in range(0, len(rows), BATCH_SIZE):
        batch = []
        for row in rows[start : start + BATCH_SIZE]:
            pinyin, initials = _search_keys(str(row.name or ""))
            batch.append(
                {"target_id": row.id, "pinyin_value": pinyin, "initials_value": initials}
            )
        bind.execute(update, batch)


def downgrade() -> None:
    raise RuntimeError("禁止丢弃持久化的拼音检索键，请从升级前保护性备份回退")
