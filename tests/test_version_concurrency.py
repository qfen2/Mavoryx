import asyncio
import os
from pathlib import Path

# Must be set before importing app modules because the async engine is created at import time.
TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import Base, SessionLocal, engine
from app.main import app
from app.migrations import ensure_storyboard_version_constraint
from app.models import StoryboardVersion


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


def _storyboard(title: str) -> dict:
    return {
        "title": title,
        "total_duration": 2.0,
        "aspect_ratio": "9:16",
        "scenes": [{
            "scene_id": "scene_01",
            "sequence": 1,
            "duration": 2.0,
            "narration": "测试旁白。",
            "visual_description": "测试画面",
            "visual_type": "illustration",
            "shots": [{
                "shot_id": "scene_01-shot1",
                "sequence": 1,
                "duration": 2.0,
                "narration_segment": "测试旁白。",
                "camera": {"shot_size": "中景", "movement": "固定", "angle": "平视"},
                "animation": {"enter": "fade", "loop": "none", "exit": "none", "easing": "ease-out"},
                "subtitles": [{"text": "测试旁白。", "in": 0, "out": 2.0, "style": "caption"}],
                "assets": [],
            }],
        }],
    }


async def _create_project(client: AsyncClient, title: str = "并发测试") -> str:
    created = await client.post(
        "/api/v1/projects",
        json={"title": title, "topic": "黑洞是什么", "target_duration": 60},
    )
    assert created.status_code == 201
    return created.json()["id"]


@pytest.mark.asyncio
async def test_sequential_put_versions_increase():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _create_project(client)
        first = await client.put(
            f"/api/v1/projects/{project_id}/storyboard", json={"storyboard": _storyboard("第一版")},
        )
        second = await client.put(
            f"/api/v1/projects/{project_id}/storyboard", json={"storyboard": _storyboard("第二版")},
        )
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["version"] == 1
        assert second.json()["version"] == 2
        assert second.json()["storyboard"]["title"] == "第二版"


@pytest.mark.asyncio
async def test_concurrent_puts_no_duplicate_versions():
    """asyncio.gather 两并发 PUT：无重复版本、双方成功或一方 409、不静默丢 payload。"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        project_id = await _create_project(client)
        payloads = [{"storyboard": _storyboard(f"并发版{i + 1}")} for i in range(2)]
        responses = await asyncio.gather(*[
            client.put(f"/api/v1/projects/{project_id}/storyboard", json=payload)
            for payload in payloads
        ])

    statuses = [response.status_code for response in responses]
    assert all(status in (200, 409) for status in statuses)

    async with SessionLocal() as db:
        rows = (await db.scalars(select(StoryboardVersion).where(
            StoryboardVersion.project_id == project_id
        ).order_by(StoryboardVersion.version))).all()

    versions = [row.version for row in rows]
    assert len(versions) == len(set(versions)), "并发保存写出了重复版本号"
    # 成功数 == 入库数：失败的（409）不占版本，成功的都不丢
    assert len(rows) == sum(1 for status in statuses if status == 200)
    for response in responses:
        if response.status_code == 200:
            matched = [r for r in rows if r.version == response.json()["version"]]
            assert matched, "成功响应的 payload 被静默丢弃"
            assert matched[0].storyboard_json["title"] == response.json()["storyboard"]["title"]


@pytest.mark.asyncio
async def test_constraint_active_and_migration_idempotent():
    """新建库（create_all 已含唯一约束）：迁移跳过且幂等，约束真实生效。"""
    assert await ensure_storyboard_version_constraint(engine) is False
    assert await ensure_storyboard_version_constraint(engine) is False

    async with SessionLocal() as db:
        db.add(StoryboardVersion(project_id="p-mig", version=1, storyboard_json={"title": "a"}))
        await db.commit()
        db.add(StoryboardVersion(project_id="p-mig", version=1, storyboard_json={"title": "b"}))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()


async def _make_legacy_engine(db_path: Path):
    """含 v1 旧表结构（无唯一约束）+ 重复版本的临时库。"""
    legacy = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with legacy.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE TABLE projects ("
            " id VARCHAR(36) NOT NULL PRIMARY KEY,"
            " title VARCHAR(200) NOT NULL,"
            " topic VARCHAR(500) NOT NULL,"
            " description TEXT,"
            " target_duration INTEGER,"
            " status VARCHAR(30),"
            " created_at DATETIME,"
            " updated_at DATETIME)"
        )
        await conn.exec_driver_sql(
            "CREATE TABLE storyboard_versions ("
            " id VARCHAR(36) NOT NULL PRIMARY KEY,"
            " project_id VARCHAR(36),"
            " version INTEGER NOT NULL,"
            " storyboard_json JSON NOT NULL,"
            " created_at DATETIME,"
            " FOREIGN KEY(project_id) REFERENCES projects (id) ON DELETE CASCADE)"
        )
        await conn.exec_driver_sql(
            "CREATE INDEX ix_storyboard_versions_project_id ON storyboard_versions (project_id)"
        )
        rows = [
            ("id-a", "p1", 1, "旧数据"),
            ("id-b", "p1", 1, "重复中的最新一行"),
            ("id-c", "p1", 2, "正常行"),
            ("id-d", "p2", 1, "另一项目"),
        ]
        for row_id, project_id, version, tag in rows:
            await conn.exec_driver_sql(
                "INSERT INTO storyboard_versions (id, project_id, version, storyboard_json, created_at) "
                f"VALUES ('{row_id}', '{project_id}', {version}, '{{\"title\": \"{tag}\"}}', NULL)"
            )
    return legacy


@pytest.mark.asyncio
async def test_migrates_legacy_duplicate_versions(tmp_path):
    """对含 v1 重复版本的旧库执行迁移：去重保留最新行、约束生效、数据保留、幂等。"""
    legacy = await _make_legacy_engine(tmp_path / "legacy.db")

    assert await ensure_storyboard_version_constraint(legacy) is True
    # 幂等：第二次执行不再迁移
    assert await ensure_storyboard_version_constraint(legacy) is False

    async with legacy.connect() as conn:
        rows = (await conn.exec_driver_sql(
            "SELECT id, project_id, version, storyboard_json FROM storyboard_versions ORDER BY id"
        )).fetchall()

    # 重复 (p1, v1) 只保留最大 rowid（最新插入）的一行：id-b；其余数据原样保留
    assert [(row[0], row[1], row[2]) for row in rows] == [
        ("id-b", "p1", 1), ("id-c", "p1", 2), ("id-d", "p2", 1),
    ]
    assert rows[0][3] == '{"title": "重复中的最新一行"}'

    # 约束生效：再插重复版本 → IntegrityError
    with pytest.raises(IntegrityError):
        async with legacy.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO storyboard_versions (id, project_id, version, storyboard_json) "
                "VALUES ('id-e', 'p1', 1, '{}')"
            )

    await legacy.dispose()
