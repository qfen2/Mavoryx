"""素材管理（M3.1）测试。

覆盖 AssetManager（生命周期 / 锁 / 幂等 / 跨项目隔离）、LocalFileStorage
（往返 / 路径穿越防护 / 删除安全）、素材端点的异常翻译、重启对账
reconcile_stale_generating，以及 ensure_generation_tasks_asset_id 迁移。

隔离手法与 test_version_concurrency.py 一致：导入 app 模块前覆盖
DATABASE_URL 指向 tests/test_mavoryx.db；autouse fixture 每测前后
drop_all/create_all；storage root 一律 monkeypatch 到 tmp_path 下，
不触碰仓库 data/。全程不调用任何真实图片生成 API（Seedream 等），
文件用本地 1x1 PNG bytes 经 LocalFileStorage 落盘。
"""

import os
from pathlib import Path

# Must be set before importing app modules because the async engine is created at import time.
TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

import app.api.routes as routes_module
from app.db import Base, SessionLocal, engine
from app.main import app
from app.migrations import ensure_generation_tasks_asset_id
from app.models import AssetShotLink, Project
from app.services.assets import manager as manager_module
from app.services.assets.manager import (
    AssetLockedError,
    AssetManager,
    AssetNotFoundError,
    InvalidAssetStateError,
    reconcile_stale_generating,
)
from app.services.assets.schemas import AssetCreate, AssetUpdate
from app.services.assets.storage import (
    LocalFileStorage,
    PathSafetyError,
    SavedFile,
    StorageError,
)

# 1x1 透明 PNG（RGBA）：真实可被 Pillow 解码的图片字节。
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


@pytest.fixture
def asset_env(tmp_path, monkeypatch):
    """临时 storage root：manager.storage 与路由层 asset_storage 一并指过去。"""
    store = LocalFileStorage(tmp_path / "assets")
    monkeypatch.setattr(manager_module, "storage", store)
    monkeypatch.setattr(routes_module, "asset_storage", store)
    return store


async def _make_project(title: str = "素材测试") -> str:
    async with SessionLocal() as db:
        row = Project(title=title, topic="黑洞是什么", target_duration=60)
        db.add(row)
        await db.flush()
        project_id = row.id
        await db.commit()
        return project_id


class TestAssetLifecycle:
    """直测 AssetManager：临时 DB + 临时 storage root。"""

    async def test_create_get_list_and_cross_project_read(self, asset_env):
        project_a = await _make_project("项目A")
        project_b = await _make_project("项目B")
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(
                db, project_a, AssetCreate(asset_id="img-1", prompt="黑洞吸积盘")
            )
            assert row.status == "pending"
            fetched = await mgr.get_asset(db, project_a, row.id)
            assert fetched.asset_id == "img-1"
            # project_id 不匹配读 -> AssetNotFoundError
            with pytest.raises(AssetNotFoundError):
                await mgr.get_asset(db, project_b, row.id)
            assert [r.asset_id for r in await mgr.list_assets(db, project_a)] == ["img-1"]
            assert await mgr.list_assets(db, project_b) == []

    async def test_valid_transitions_full_path(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-2", prompt="p"))
            # pending -> generating -> ready（先真实落盘再 mark_ready）
            row = await mgr.mark_generating(db, project_id, row.id)
            saved = asset_env.save_file(project_id, row.id, PNG_1X1, "png")
            row = await mgr.mark_ready(db, project_id, row.id, saved, provider="test", model="m-1")
            assert row.status == "ready"
            assert row.file_path == saved.relative_path
            assert (row.width, row.height) == (1, 1)
            assert row.mime_type == "image/png"
            # ready -> pending（显式重生成准备，retry_count 不动）
            row = await mgr.prepare_retry(db, project_id, row.id)
            assert row.status == "pending"
            assert row.retry_count == 0
            # generating -> failed -> pending（retry_count+1）
            row = await mgr.mark_generating(db, project_id, row.id)
            row = await mgr.mark_failed(db, project_id, row.id, "生成超时")
            assert row.error_message == "生成超时"
            row = await mgr.prepare_retry(db, project_id, row.id)
            assert row.status == "pending"
            assert row.retry_count == 1
            # pending -> cancelled -> pending
            row = await mgr.set_status(db, project_id, row.id, "cancelled")
            row = await mgr.prepare_retry(db, project_id, row.id)
            assert row.status == "pending"
            assert row.retry_count == 2

    async def test_invalid_transitions_rejected(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-3"))
            with pytest.raises(InvalidAssetStateError):
                # pending -> failed 非法（生成路径不直接 pending→failed；
                # pending→ready 已随 M3.3 manual 上传路径合法化）
                await mgr.set_status(db, project_id, row.id, "failed", error_message="x")
            row = await mgr.mark_generating(db, project_id, row.id)
            with pytest.raises(InvalidAssetStateError):
                await mgr.set_status(db, project_id, row.id, "pending")  # generating -> pending
            saved = asset_env.save_file(project_id, row.id, PNG_1X1, "png")
            row = await mgr.mark_ready(db, project_id, row.id, saved)
            with pytest.raises(InvalidAssetStateError):
                await mgr.set_status(db, project_id, row.id, "ready")  # ready -> ready

    async def test_mark_ready_without_file_keeps_generating(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-4"))
            row = await mgr.mark_generating(db, project_id, row.id)
            ghost = SavedFile(
                relative_path=f"{project_id}/{row.id}/original.png",
                absolute_path=asset_env.root / project_id / row.id / "original.png",
                size=len(PNG_1X1),
                mime_type="image/png",
            )
            with pytest.raises(StorageError):
                await mgr.mark_ready(db, project_id, row.id, ghost)
            fresh = await mgr.get_asset(db, project_id, row.id)
            assert fresh.status == "generating"
            assert fresh.file_path is None

    async def test_mark_failed_persists_error_message(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-5"))
            await mgr.mark_generating(db, project_id, row.id)
            with pytest.raises(InvalidAssetStateError):
                await mgr.mark_failed(db, project_id, row.id, "")  # 空信息拒绝
            await mgr.mark_failed(db, project_id, row.id, "内容审核未通过")
            await db.commit()
        async with SessionLocal() as db:
            fresh = await mgr.get_asset(db, project_id, row.id)
            assert fresh.status == "failed"
            assert fresh.error_message == "内容审核未通过"

    async def test_generating_locks_conflicting_operations(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-6"))
            row = await mgr.mark_generating(db, project_id, row.id)
            with pytest.raises(AssetLockedError):
                await mgr.update_asset(db, project_id, row.id, AssetUpdate(prompt="x"))
            with pytest.raises(AssetLockedError):
                await mgr.prepare_retry(db, project_id, row.id)
            with pytest.raises(AssetLockedError):
                await mgr.delete_asset(db, project_id, row.id)

    async def test_create_idempotence_protects_ready_metadata(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            # pending 态二次 create：更新已显式提供的元数据
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-7", prompt="初版"))
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-7", prompt="二版"))
            assert row.prompt == "二版"
            # ready 态二次 create：保护元数据，prompt 不被覆盖
            await mgr.mark_generating(db, project_id, row.id)
            saved = asset_env.save_file(project_id, row.id, PNG_1X1, "png")
            row = await mgr.mark_ready(db, project_id, row.id, saved)
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-7", prompt="三版"))
            assert row.prompt == "二版"
            assert row.status == "ready"


class TestAssetStorage:
    """直测 LocalFileStorage：tmp_path root，不碰 DB。"""

    def test_save_and_read_roundtrip(self, tmp_path):
        store = LocalFileStorage(tmp_path / "assets")
        saved = store.save_file("proj-1", "asset-1", PNG_1X1, ".png")
        assert saved.relative_path == "proj-1/asset-1/original.png"
        assert saved.size == len(PNG_1X1)
        assert saved.mime_type == "image/png"
        assert (saved.width, saved.height) == (1, 1)  # Pillow 为项目依赖
        assert store.file_exists("proj-1", "asset-1", "proj-1/asset-1/original.png")
        path = store.absolute_path("proj-1", "asset-1", "original.png")
        assert path.read_bytes() == PNG_1X1

    def test_path_traversal_rejected(self, tmp_path):
        store = LocalFileStorage(tmp_path / "assets")
        with pytest.raises(PathSafetyError):
            store.dir_for("../evil", "asset-1")
        with pytest.raises(PathSafetyError):
            store.dir_for("proj-1", "C:/evil")
        with pytest.raises(PathSafetyError):
            store.save_file("proj-1", "asset-1", PNG_1X1, "../evil")
        # file_exists 候选逃出 root 一律 False，不抛异常
        assert not store.file_exists("proj-1", "asset-1", "../../evil.png")
        assert not store.file_exists("proj-1", "asset-1", str(tmp_path / "evil.png"))

    def test_delete_dir_safety_and_idempotence(self, tmp_path):
        store = LocalFileStorage(tmp_path / "assets")
        store.save_file("proj-1", "asset-1", PNG_1X1, "png")
        target = store.dir_for("proj-1", "asset-1")
        assert target.exists()
        store.delete_dir("proj-1", "asset-1")
        assert not target.exists()
        # 目录不存在时幂等不抛（回归保护：路由删除 pending 无文件素材曾误抛）
        store.delete_dir("proj-1", "asset-1")
        # renders 段拒绝；root 本身/父级经由段校验先行拒绝
        with pytest.raises(PathSafetyError):
            store.delete_dir("renders", "asset-1")
        with pytest.raises(PathSafetyError):
            store.delete_dir("..", "asset-1")


class TestAssetLinks:
    """Shot 关联幂等与跨项目隔离（manager 层）。"""

    async def test_link_idempotent_and_unlink(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            # create 带 shot_id 即建 link
            row = await mgr.create_asset(
                db, project_id, AssetCreate(asset_id="img-8", shot_id="shot-1")
            )
            assert [a.id for a in await mgr.list_for_shot(db, project_id, "shot-1")] == [row.id]
            # 二次关联幂等：不重复建 link
            await mgr.link_shot(db, project_id, row.id, "shot-1")
            links = (await db.scalars(select(AssetShotLink.id))).all()
            assert len(links) == 1
            await mgr.link_shot(db, project_id, row.id, "shot-2")
            await mgr.unlink_shot(db, project_id, row.id, "shot-1")
            assert [a.id for a in await mgr.list_for_shot(db, project_id, "shot-1")] == []
            assert [a.id for a in await mgr.list_for_shot(db, project_id, "shot-2")] == [row.id]
            # unlink 不存在的关联 -> AssetNotFoundError
            with pytest.raises(AssetNotFoundError):
                await mgr.unlink_shot(db, project_id, row.id, "shot-1")

    async def test_cross_project_isolation(self, asset_env):
        project_a = await _make_project("项目A")
        project_b = await _make_project("项目B")
        mgr = AssetManager()
        async with SessionLocal() as db:
            row_a = await mgr.create_asset(
                db, project_a, AssetCreate(asset_id="img-9", shot_id="shot-x")
            )
            row_b = await mgr.create_asset(
                db, project_b, AssetCreate(asset_id="img-9", shot_id="shot-x")
            )
            # 项目 B 的 manager 读不到项目 A 的素材
            with pytest.raises(AssetNotFoundError):
                await mgr.get_asset(db, project_b, row_a.id)
            # list_for_shot(B) 不返回 A 的素材
            got_b = await mgr.list_for_shot(db, project_b, "shot-x")
            assert [a.id for a in got_b] == [row_b.id]


class TestAssetAPI:
    """HTTP 层：httpx AsyncClient + ASGITransport，隔离 DB + 临时 storage。"""

    async def _make_project_via_api(self, client: AsyncClient) -> str:
        created = await client.post(
            "/api/v1/projects",
            json={"title": "素材项目", "topic": "黑洞是什么", "target_duration": 60},
        )
        assert created.status_code == 201
        return created.json()["id"]

    async def _create_asset(self, client: AsyncClient, project_id: str, **overrides) -> str:
        payload = {"asset_id": "img-api", "prompt": "星云", **overrides}
        created = await client.post(f"/api/v1/projects/{project_id}/assets", json=payload)
        assert created.status_code == 201
        return created.json()["id"]

    async def test_create_list_get_and_404(self, asset_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await self._make_project_via_api(client)
            asset_db_id = await self._create_asset(client, project_id, asset_id="img-api-1")
            listing = await client.get(f"/api/v1/projects/{project_id}/assets")
            assert listing.status_code == 200
            body = listing.json()
            assert body["total"] == 1
            assert body["items"][0]["id"] == asset_db_id
            detail = await client.get(f"/api/v1/assets/{asset_db_id}")
            assert detail.status_code == 200
            assert detail.json()["asset_id"] == "img-api-1"
            missing = await client.get("/api/v1/assets/no-such-asset")
            assert missing.status_code == 404

    async def test_patch_delete_and_retry(self, asset_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await self._make_project_via_api(client)
            asset_db_id = await self._create_asset(client, project_id, asset_id="img-api-2")
            patched = await client.patch(
                f"/api/v1/assets/{asset_db_id}", json={"prompt": "改后提示词"}
            )
            assert patched.status_code == 200
            assert patched.json()["prompt"] == "改后提示词"
            # DELETE：pending 无文件素材 -> 204（目录不存在幂等成功）
            deleted = await client.delete(f"/api/v1/assets/{asset_db_id}")
            assert deleted.status_code == 204
            assert (await client.get(f"/api/v1/assets/{asset_db_id}")).status_code == 404
            # retry：failed -> 200；再 retry（pending -> pending 非法）-> 409
            asset_db_id = await self._create_asset(client, project_id, asset_id="img-api-3")
            mgr = AssetManager()
            async with SessionLocal() as db:
                await mgr.mark_generating(db, project_id, asset_db_id)
                await mgr.mark_failed(db, project_id, asset_db_id, "生成失败")
                await db.commit()
            retried = await client.post(f"/api/v1/assets/{asset_db_id}/retry")
            assert retried.status_code == 200
            assert retried.json()["status"] == "pending"
            assert retried.json()["retry_count"] == 1
            conflict = await client.post(f"/api/v1/assets/{asset_db_id}/retry")
            assert conflict.status_code == 409

    async def test_file_and_file_check_endpoints(self, asset_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await self._make_project_via_api(client)
            asset_db_id = await self._create_asset(client, project_id, asset_id="img-api-4")
            # 无文件：file 404 / file-check file_present=False
            assert (await client.get(f"/api/v1/assets/{asset_db_id}/file")).status_code == 404
            check = await client.get(f"/api/v1/assets/{asset_db_id}/file-check")
            assert check.status_code == 200
            assert check.json() == {"id": asset_db_id, "file_present": False}
            # 真实落盘 + mark_ready 后取回
            mgr = AssetManager()
            async with SessionLocal() as db:
                await mgr.mark_generating(db, project_id, asset_db_id)
                saved = asset_env.save_file(project_id, asset_db_id, PNG_1X1, "png")
                await mgr.mark_ready(db, project_id, asset_db_id, saved)
                await db.commit()
            served = await client.get(f"/api/v1/assets/{asset_db_id}/file")
            assert served.status_code == 200
            assert served.headers["content-type"].startswith("image/png")
            assert served.content == PNG_1X1
            check = await client.get(f"/api/v1/assets/{asset_db_id}/file-check")
            assert check.json()["file_present"] is True

    async def test_link_endpoint_idempotent(self, asset_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await self._make_project_via_api(client)
            asset_db_id = await self._create_asset(client, project_id, asset_id="img-api-5")
            first = await client.post(
                f"/api/v1/assets/{asset_db_id}/links", json={"shot_id": "shot-1"}
            )
            assert first.status_code == 201
            again = await client.post(
                f"/api/v1/assets/{asset_db_id}/links", json={"shot_id": "shot-1"}
            )
            assert again.status_code == 200  # 幂等：不重复建 link
            shot_assets = await client.get(
                f"/api/v1/projects/{project_id}/shots/shot-1/assets"
            )
            assert [a["id"] for a in shot_assets.json()] == [asset_db_id]
            unlinked = await client.delete(f"/api/v1/assets/{asset_db_id}/links/shot-1")
            assert unlinked.status_code == 204
            shot_assets = await client.get(
                f"/api/v1/projects/{project_id}/shots/shot-1/assets"
            )
            assert shot_assets.json() == []

    async def test_project_not_found(self, asset_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                "/api/v1/projects/missing-project/assets", json={"asset_id": "img-x"}
            )
            assert created.status_code == 404
            listing = await client.get("/api/v1/projects/missing-project/assets")
            assert listing.status_code == 404


class TestAssetReconcile:
    """进程重启对账：以磁盘实际文件为准，不信 DB 状态。"""

    async def test_reconcile_stale_generating_rows(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            missing = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-r1"))
            await mgr.mark_generating(db, project_id, missing.id)
            present = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-r2"))
            await mgr.mark_generating(db, project_id, present.id)
            saved = asset_env.save_file(project_id, present.id, PNG_1X1, "png")
            present.file_path = saved.relative_path
            await db.commit()
        async with SessionLocal() as db:
            affected = await reconcile_stale_generating(db)
            await db.commit()
        assert set(affected) == {missing.id, present.id}
        async with SessionLocal() as db:
            row_missing = await mgr.get_asset(db, project_id, missing.id)
            assert row_missing.status == "failed"
            assert row_missing.error_message == "进程重启中断，文件缺失"
            row_present = await mgr.get_asset(db, project_id, present.id)
            assert row_present.status == "ready"

    async def test_reconcile_idempotent(self, asset_env):
        project_id = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, project_id, AssetCreate(asset_id="img-r3"))
            await mgr.mark_generating(db, project_id, row.id)
            await db.commit()
        # 第二次跑：已无 generating 行，结果不变化
        for expected in ({row.id}, set()):
            async with SessionLocal() as db:
                affected = await reconcile_stale_generating(db)
                await db.commit()
            assert set(affected) == expected
        async with SessionLocal() as db:
            fresh = await mgr.get_asset(db, project_id, row.id)
            assert fresh.status == "failed"


class TestAssetMigration:
    """ensure_generation_tasks_asset_id：旧库补列、数据保留、幂等。"""

    async def test_adds_asset_id_to_legacy_table(self, tmp_path):
        # 建无 asset_id 列的旧 generation_tasks 表并插入旧数据
        legacy = create_async_engine(
            f"sqlite+aiosqlite:///{(tmp_path / 'legacy_tasks.db').as_posix()}"
        )
        async with legacy.begin() as conn:
            await conn.exec_driver_sql(
                "CREATE TABLE generation_tasks ("
                " id VARCHAR(36) NOT NULL PRIMARY KEY,"
                " project_id VARCHAR(36),"
                " task_type VARCHAR(40) NOT NULL,"
                " status VARCHAR(30),"
                " progress INTEGER,"
                " current_step VARCHAR(200),"
                " error_message TEXT,"
                " retry_count INTEGER,"
                " started_at DATETIME,"
                " completed_at DATETIME,"
                " created_at DATETIME)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO generation_tasks (id, project_id, task_type, status, retry_count) "
                "VALUES ('task-1', 'p1', 'storyboard', 'done', 0)"
            )
        assert await ensure_generation_tasks_asset_id(legacy) is True
        assert await ensure_generation_tasks_asset_id(legacy) is False  # 幂等
        async with legacy.connect() as conn:
            cols = [
                row[1]
                for row in (
                    await conn.exec_driver_sql("PRAGMA table_info('generation_tasks')")
                ).fetchall()
            ]
            rows = (
                await conn.exec_driver_sql("SELECT id, asset_id FROM generation_tasks")
            ).fetchall()
        assert "asset_id" in cols
        assert rows == [("task-1", None)]  # 旧行保留，新列可空
        await legacy.dispose()

    async def test_skips_when_column_already_present(self):
        """新建库（create_all 已含 asset_id 列）：跳过且幂等。"""
        assert await ensure_generation_tasks_asset_id(engine) is False
        assert await ensure_generation_tasks_asset_id(engine) is False
