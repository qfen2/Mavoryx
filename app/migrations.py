"""增量数据库迁移：不重建库、不动数据（除声明要去重的行）。

迁移项：
1. storyboard_versions 补 (project_id, version) 唯一约束（M2.5）。
   - 幂等：启动时检查，已迁移则跳过（可安全反复执行）。
   - 先查重删除重复行（保留每组最大 rowid 的一行），再建约束——必须先于建约束执行。
   - SQLite 走「建新表 → INSERT SELECT → DROP 旧表 → RENAME」路径（SQLite 的
     ALTER TABLE 无法直接 ADD CONSTRAINT）；整个重建在一个事务内完成。
   - PostgreSQL 分支：SQLite 不支持 ADD CONSTRAINT，PG 上应走
     `ALTER TABLE storyboard_versions ADD CONSTRAINT uq_storyboard_versions_project_version
     UNIQUE (project_id, version)`（先按 (project_id, version) 去重保留每组最新一行，
     可用 ctid 比较）。当前部署以 SQLite 为主，PG 路径仅留判断分支与注释，不在此执行。
2. generation_tasks 补 asset_id / task_payload 两个可空列（M3.1：任务↔素材关联；
   M3.2 阶段 2：task_payload 批量任务载荷 JSON，SQLite 用 TEXT 存 JSON 串）。
   - SQLite: PRAGMA table_info 逐列检查后 ALTER TABLE ADD COLUMN（幂等，每列独立补）。
   - PG: ALTER TABLE ADD COLUMN 本身幂等（IF NOT EXISTS 语义可用 DO 块包裹），
     当前部署以 SQLite 为主，非 SQLite 方言跳过并留注释。

assets / asset_shot_links 为全新表，由 Base.metadata.create_all 创建，无需迁移。
"""

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

_TABLE = "storyboard_versions"

# 与 app.models.StoryboardVersion 的 create_all 输出保持一致，仅多出唯一约束。
_REBUILD_SQL = [
    f"""
    CREATE TABLE {_TABLE}_migrate_v1 (
        id VARCHAR(36) NOT NULL,
        project_id VARCHAR(36),
        version INTEGER NOT NULL,
        storyboard_json JSON NOT NULL,
        created_at DATETIME,
        PRIMARY KEY (id),
        UNIQUE (project_id, version),
        FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE
    )
    """,
    f"""
    INSERT INTO {_TABLE}_migrate_v1 (id, project_id, version, storyboard_json, created_at)
    SELECT id, project_id, version, storyboard_json, created_at FROM {_TABLE}
    """,
    f"DROP TABLE {_TABLE}",
    f"ALTER TABLE {_TABLE}_migrate_v1 RENAME TO {_TABLE}",
    f"CREATE INDEX ix_{_TABLE}_project_id ON {_TABLE} (project_id)",
]


async def _sqlite_has_unique_constraint(conn) -> bool:
    """检测 storyboard_versions 是否已有 (project_id, version) 唯一约束/索引。

    UNIQUE 表约束在 SQLite 中体现为 origin='u' 的 sqlite_autoindex。
    """
    rows = (await conn.exec_driver_sql(f"PRAGMA index_list('{_TABLE}')")).fetchall()
    # row: (seq, name, unique, origin, partial)
    for row in rows:
        if not row[2] or row[3] not in ("u", "pk", "c"):
            continue
        info = (await conn.exec_driver_sql(f"PRAGMA index_info('{row[1]}')")).fetchall()
        if [col[2] for col in info] == ["project_id", "version"]:
            return True
    return False


async def _sqlite_dedupe(conn) -> None:
    """删除 (project_id, version) 重复行，保留每组最大 rowid（最新插入）的一行。"""
    duplicates = (await conn.exec_driver_sql(
        f"SELECT project_id, version, COUNT(*) AS cnt, MAX(rowid) AS keep_rowid "
        f"FROM {_TABLE} GROUP BY project_id, version HAVING COUNT(*) > 1"
    )).fetchall()
    if not duplicates:
        return
    for project_id, version, cnt, keep_rowid in duplicates:
        logger.warning(
            "storyboard_versions 存在重复版本：project_id=%s version=%s 共 %s 行，"
            "保留最新一行（rowid=%s），其余删除",
            project_id, version, cnt, keep_rowid,
        )
    await conn.exec_driver_sql(
        f"DELETE FROM {_TABLE} WHERE rowid NOT IN "
        f"(SELECT MAX(rowid) FROM {_TABLE} GROUP BY project_id, version)"
    )


async def ensure_storyboard_version_constraint(engine: AsyncEngine) -> bool:
    """确保 storyboard_versions 带有 (project_id, version) 唯一约束（幂等）。

    返回 True 表示本次执行了迁移，False 表示无需迁移（表不存在或已迁移）。
    """
    if engine.dialect.name != "sqlite":
        # PostgreSQL 路径（见模块 docstring）：先去重，再
        # ALTER TABLE ... ADD CONSTRAINT ... UNIQUE (project_id, version)。
        # 当前部署以 SQLite 为主，非 SQLite 方言跳过本迁移。
        logger.info("非 SQLite 方言（%s），跳过 storyboard_versions 唯一约束迁移", engine.dialect.name)
        return False

    async with engine.begin() as conn:
        exists = (await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='storyboard_versions'"
        )).first()
        if not exists:
            return False
        if await _sqlite_has_unique_constraint(conn):
            return False
        logger.info("storyboard_versions 缺少 (project_id, version) 唯一约束，执行增量迁移")
        await _sqlite_dedupe(conn)
        for statement in _REBUILD_SQL:
            await conn.execute(text(statement))
        return True


_TASK_TABLE = "generation_tasks"
_TASK_COL = "asset_id"
_TASK_COL_PAYLOAD = "task_payload"

async def ensure_generation_tasks_asset_id(engine: AsyncEngine) -> bool:
    """为 generation_tasks 补 asset_id / task_payload 两个可空列（幂等；SQLite 路径）。

    - asset_id：任务↔单个素材关联（M3.1）。
    - task_payload：批量任务载荷 JSON，素材批量任务存 {"asset_ids": [...]}
      （M3.2 阶段 2）。SQLite 以 TEXT 存 JSON 串（ALTER TABLE ADD COLUMN
      task_payload TEXT），SQLAlchemy JSON 类型读写兼容（读写均走 JSON 序列化）。
    - 已迁移 asset_id 的旧库再跑时，只补缺的列（每列独立 PRAGMA table_info 检查）。
    - 返回 True 表示本次执行了迁移（至少补了一列），False 表示无需迁移。

    assets / asset_shot_links 为全新表，由 create_all 创建，无需迁移。
    """
    if engine.dialect.name != "sqlite":
        logger.info(
            "非 SQLite 方言（%s），跳过 generation_tasks.asset_id/task_payload 迁移",
            engine.dialect.name,
        )
        return False
    async with engine.begin() as conn:
        exists = (await conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='generation_tasks'"
        )).first()
        if not exists:
            return False
        existing = {
            col[1]
            for col in (await conn.exec_driver_sql(f"PRAGMA table_info('{_TASK_TABLE}')")).fetchall()
        }
        migrated = False
        if _TASK_COL not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE {_TASK_TABLE} ADD COLUMN {_TASK_COL} VARCHAR(36)"
            )
            logger.info("generation_tasks 补 asset_id 列完成")
            migrated = True
        if _TASK_COL_PAYLOAD not in existing:
            await conn.exec_driver_sql(
                f"ALTER TABLE {_TASK_TABLE} ADD COLUMN {_TASK_COL_PAYLOAD} TEXT"
            )
            logger.info("generation_tasks 补 task_payload 列完成")
            migrated = True
        return migrated
