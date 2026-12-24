"""全量恢复前重新验证包内容、共享配置、统计归属及文件关联。"""

import json
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from app.repositories.backup import TABLES
from app.repositories.backup_plan import PLAN_KEY
from app.repositories.files import files
from app.repositories.icon_library import LIBRARY_KEY, library_file_ids, parse_library
from app.repositories.settings import SITE_KEY
from app.repositories.task_plans import PLANS_KEY
from app.repositories.task_policy import POLICY_KEY
from app.schemas.backup_plan import StoredBackupPlan
from app.schemas.settings import SiteSettings
from app.schemas.task_plan import StoredTaskPlans
from app.schemas.tasks import TaskPolicies
from app.services.files import Storage
from app.services.restore_preview import _read, records

MAX_LOGICAL_BYTES = 128 * 1024**2
MAX_ROWS = 250000
BUILTIN = "00000000-0000-7000-8000-000000000001"


def validate_tables(tables: dict[str, list[dict[str, Any]]]) -> None:
    """检查内置分类及小时记录，配置只能来自白名单业务键。"""
    for row in tables["categories"]:
        if row["builtin"] != int(row["id"] == BUILTIN) or len(row["name"]) > 60:
            raise ValueError("内置分类异常")
        if row["builtin"] and row["name"] != "未分类":
            raise ValueError("内置分类被更名")
    sites = {row["id"]: row for row in tables["websites"]}
    expired = {row["id"] for row in tables["expired_sites"]}
    if expired.intersection(sites):
        raise ValueError("过期记录仍在目录中")
    counts: Counter[str] = Counter()
    for name in ("hourly_visits", "archived_visits"):
        for row in tables[name]:
            hour = datetime.fromisoformat(row["hour"])
            if (
                hour.tzinfo is None
                or hour.minute
                or hour.second
                or hour.microsecond
                or row["visits"] < 0
            ):
                raise ValueError("小时统计异常")
            if name == "hourly_visits":
                if row["site_id"] not in sites:
                    raise ValueError("统计引用异常")
                counts[row["site_id"]] += row["visits"]
            elif row["site_id"] not in expired:
                raise ValueError("归档引用异常")
    if any(counts[key] != row["visit_count"] for key, row in sites.items()):
        raise ValueError("访问统计合计不一致")
    config = {row["key"]: row for row in tables["shared_settings"]}
    if (
        set(config) - {SITE_KEY, PLAN_KEY, LIBRARY_KEY, POLICY_KEY, PLANS_KEY}
        or SITE_KEY not in config
    ):
        raise ValueError("备份配置不完整")
    policy = SiteSettings.model_validate_json(config[SITE_KEY]["payload"])
    category_ids = {row["id"] for row in tables["categories"]}
    if any(rule.category_id not in category_ids for rule in policy.classification_rules):
        raise ValueError("分类规则目标不存在")
    if LIBRARY_KEY in config:
        library = parse_library(
            int(config[LIBRARY_KEY]["version"]), str(config[LIBRARY_KEY]["payload"])
        )
        asset_ids = {str(row["id"]) for row in tables[files.name]}
        if not library_file_ids(library) <= asset_ids:
            raise ValueError("团队图标库引用缺失")
    if POLICY_KEY in config:
        execution = TaskPolicies.model_validate_json(config[POLICY_KEY]["payload"])
        if execution.version != config[POLICY_KEY]["version"]:
            raise ValueError("任务执行策略版本异常")
    if PLANS_KEY in config:
        schedules = StoredTaskPlans.model_validate_json(config[PLANS_KEY]["payload"])
        if schedules.version != config[PLANS_KEY]["version"]:
            raise ValueError("任务计划版本异常")
    if PLAN_KEY in config:
        plan = StoredBackupPlan.model_validate_json(config[PLAN_KEY]["payload"])
        if plan.version != config[PLAN_KEY]["version"]:
            raise ValueError("备份计划版本异常")
    else:
        plan = StoredBackupPlan(version=0, enabled=True, time="03:00")
        tables["shared_settings"].append(
            {"key": PLAN_KEY, "version": 0, "payload": plan.model_dump_json()}
        )


def prepare_full(
    path: Path, token: str, storage: Storage | None
) -> dict[str, list[dict[str, Any]]]:
    """只使用同一只读文件句柄的校验结果，资源先复制到内容寻址存储。"""
    data = _read(path)
    if data["token"] != token:
        raise ValueError("目标备份已变化")
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        if sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest() != token:
            raise ValueError("备份已变化")
        sizes = [archive.getinfo(f"{table.name}.jsonl").file_size for table in (*TABLES, files)]
        if sum(sizes) > MAX_LOGICAL_BYTES or sum(manifest["counts"].values()) > MAX_ROWS:
            raise ValueError("恢复规模超限")
        tables = {}
        for table in (*TABLES, files):
            name = f"{table.name}.jsonl"
            if sha256(archive.read(name)).hexdigest() != manifest["sha256"][name]:
                raise ValueError("共享数据已变化")
            tables[table.name] = list(records(archive, table, manifest["counts"][table.name]))
        validate_tables(tables)
        for row in tables[files.name]:
            digest = row["digest"]
            with archive.open(f"objects/{digest}") as stream:
                content = stream.read(row["size"] + 1)
            if len(content) != row["size"] or sha256(content).hexdigest() != digest:
                raise ValueError("资源校验失败")
            if storage is not None:
                storage.put(digest, content)
    return tables
