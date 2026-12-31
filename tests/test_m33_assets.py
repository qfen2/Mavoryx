"""M3.3 素材编辑测试：扫描识别 / 手动上传 / 镜像回写 / 生命周期扩展。

隔离手法与 test_assets.py 一致：导入 app 前覆盖 DATABASE_URL 到
tests/test_mavoryx.db；autouse drop_all/create_all；storage root 一律
monkeypatch 到 tmp_path。零真实网络/生成 API 调用。
"""

import os
from pathlib import Path

TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import app.api.routes as routes_module
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import AssetShotLink, Project, StoryboardVersion
from app.services.assets import lifecycle
from app.services.assets import manager as manager_module
from app.services.assets.manager import AssetLockedError, AssetManager
from app.services.assets.schemas import AssetCreate
from app.services.assets.storage import LocalFileStorage, PathSafetyError
from app.services.generation import save_storyboard_version, sync_assets_mirror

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
    store = LocalFileStorage(tmp_path / "assets")
    monkeypatch.setattr(manager_module, "storage", store)
    monkeypatch.setattr(routes_module, "asset_storage", store)
    return store


async def _make_project(title: str = "M3.3 测试") -> str:
    async with SessionLocal() as db:
        row = Project(title=title, topic="黑洞", target_duration=60)
        db.add(row)
        await db.flush()
        pid = row.id
        await db.commit()
        return pid


def _spec(aid: str, method: str = "ai-image", req: str = "", status: str = "pending") -> dict:
    return {"asset_id": aid, "type": "image", "generation_method": method,
            "requirement": req, "status": status, "ref": None}


def _storyboard(assets_per_shot: list[list[dict]]) -> dict:
    shots = []
    for i, assets in enumerate(assets_per_shot, start=1):
        shots.append({
            "shot_id": f"scene_01-shot{i}", "sequence": i, "duration": 1.0,
            "narration_segment": "",
            "camera": {"shot_size": "中景", "movement": "固定", "angle": "平视"},
            "animation": {"enter": "fade", "loop": "none", "exit": "none",
                          "easing": "ease-out"},
            "subtitles": [],
            "assets": assets,
        })
    n = float(len(shots))
    return {
        "title": "M3.3 测试", "total_duration": n, "aspect_ratio": "9:16",
        "scenes": [{
            "scene_id": "scene_01", "sequence": 1, "duration": n,
            "narration": "测试旁白。", "visual_description": "测试画面",
            "visual_type": "illustration", "shots": shots,
        }],
    }


async def _save_sb(project_id: str, sb: dict) -> int:
    async with SessionLocal() as db:
        row = await save_storyboard_version(db, project_id, sb)
        return row.version


class TestScan:
    """sync_from_storyboard 扫描识别规则。"""

    async def test_scan_creates_only_ai_image_rows(self, asset_env):
        pid = await _make_project()
        await _save_sb(pid, _storyboard([
            [_spec("a1", req="画面A"), _spec("a2", "undecided", "B"),
             _spec("a3", "none", "")],
            [_spec("a1", req="画面A")],  # 跨镜头复用同一 asset_id
        ]))
        mgr = AssetManager()
        async with SessionLocal() as db:
            r1 = await mgr.sync_from_storyboard(db, pid)
            await db.commit()
        assert r1["created"] == 1
        keys = {a.asset_id for a in r1["assets"]}
        assert keys == {"a1"}  # 仅 ai-image 进入素材体系
        async with SessionLocal() as db:
            rows = (await db.execute(
                select(manager_module.Asset).where(manager_module.Asset.project_id == pid)
            )).scalars().all()
            assert [r.asset_id for r in rows] == ["a1"]
            assert rows[0].status == "pending"
            assert rows[0].prompt == "画面A"
            links = (await db.execute(select(AssetShotLink).where(
                AssetShotLink.asset_db_id == rows[0].id))).scalars().all()
            assert {l.shot_id for l in links} == {"scene_01-shot1", "scene_01-shot2"}

    async def test_scan_idempotent(self, asset_env):
        pid = await _make_project()
        await _save_sb(pid, _storyboard([[_spec("a1", req="画面A")]]))
        mgr = AssetManager()
        async with SessionLocal() as db:
            first = await mgr.sync_from_storyboard(db, pid)
            await db.commit()
        async with SessionLocal() as db:
            second = await mgr.sync_from_storyboard(db, pid)
            await db.commit()
        assert first["created"] == 1
        assert second["created"] == 0
        assert second["updated"] == 0

    async def test_scan_fills_empty_prompt(self, asset_env):
        pid = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            await mgr.create_asset(db, pid, AssetCreate(asset_id="a1"))
            await db.commit()
        await _save_sb(pid, _storyboard([[_spec("a1", req="补全的需求")]]))
        async with SessionLocal() as db:
            r = await mgr.sync_from_storyboard(db, pid)
            await db.commit()
        assert r["created"] == 0
        assert r["updated"] >= 1
        async with SessionLocal() as db:
            row = (await db.execute(select(manager_module.Asset).where(
                manager_module.Asset.project_id == pid))).scalar_one()
            assert row.prompt == "补全的需求"


class TestUpload:
    """upload_file 手动上传/替换路径。"""

    async def test_pending_to_ready(self, asset_env):
        pid = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, pid, AssetCreate(asset_id="u1"))
            await db.commit()
            updated = await mgr.upload_file(db, pid, row.id, PNG_1X1, "pic.png")
            await db.commit()
        assert updated.status == "ready"
        assert updated.provider == "manual-upload"
        assert updated.file_size == len(PNG_1X1)
        assert updated.width == 1 and updated.height == 1
        assert asset_env.file_exists(pid, updated.id, updated.file_path)

    async def test_generating_locked(self, asset_env):
        pid = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, pid, AssetCreate(asset_id="u2"))
            await mgr.mark_generating(db, pid, row.id)
            await db.commit()
            with pytest.raises(AssetLockedError):
                await mgr.upload_file(db, pid, row.id, PNG_1X1, "pic.png")

    async def test_bad_extension_rejected(self, asset_env):
        pid = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, pid, AssetCreate(asset_id="u3"))
            await db.commit()
            with pytest.raises(PathSafetyError):
                await mgr.upload_file(db, pid, row.id, b"x", "evil.exe")

    async def test_failed_to_ready(self, asset_env):
        pid = await _make_project()
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, pid, AssetCreate(asset_id="u4"))
            await mgr.mark_generating(db, pid, row.id)
            await mgr.mark_failed(db, pid, row.id, "生成失败")
            await db.commit()
            updated = await mgr.upload_file(db, pid, row.id, PNG_1X1, "fix.jpg")
            await db.commit()
        assert updated.status == "ready"
        assert updated.error_message is None


class TestLifecycleExtension:
    """M3.3 manual 上传路径的状态机扩展。"""

    def test_manual_transitions_legal(self):
        for src in ("pending", "failed", "cancelled"):
            assert lifecycle.can_transition(src, "ready")
        assert lifecycle.can_transition("generating", "ready")

    def test_still_illegal_transitions(self):
        assert not lifecycle.can_transition("ready", "generating")
        assert not lifecycle.can_transition("pending", "failed")
        assert not lifecycle.can_transition("generating", "pending")


async def _latest_sb(db, pid: str) -> StoryboardVersion:
    return await db.scalar(
        select(StoryboardVersion).where(StoryboardVersion.project_id == pid)
        .order_by(StoryboardVersion.version.desc()).limit(1)
    )


class TestMirror:
    """Asset 行状态 → Storyboard AssetSpec 镜像回写。"""

    async def test_mirror_writes_new_version_on_change(self, asset_env):
        pid = await _make_project()
        v1 = await _save_sb(pid, _storyboard([[_spec("m1", req="画面")]]))
        mgr = AssetManager()
        async with SessionLocal() as db:
            row = await mgr.create_asset(db, pid, AssetCreate(asset_id="m1"))
            await mgr.mark_generating(db, pid, row.id)
            saved = asset_env.save_file(pid, row.id, PNG_1X1, "png")
            await mgr.mark_ready(db, pid, row.id, saved)
            await db.commit()
            file_path = row.file_path
        await sync_assets_mirror(pid)
        async with SessionLocal() as db:
            latest = await _latest_sb(db, pid)
            spec = latest.storyboard_json["scenes"][0]["shots"][0]["assets"][0]
            assert latest.version == v1 + 1
            assert spec["status"] == "ready"
            assert spec["ref"] == file_path
        # 无变化时不得再写新版本（防版本稀释）
        await sync_assets_mirror(pid)
        async with SessionLocal() as db:
            latest = await _latest_sb(db, pid)
            assert latest.version == v1 + 1

    async def test_mirror_failed_and_cancelled(self, asset_env):
        pid = await _make_project()
        await _save_sb(pid, _storyboard([[_spec("m2"), _spec("m3")]]))
        mgr = AssetManager()
        async with SessionLocal() as db:
            r2 = await mgr.create_asset(db, pid, AssetCreate(asset_id="m2"))
            await mgr.mark_generating(db, pid, r2.id)
            await mgr.mark_failed(db, pid, r2.id, "生成失败")
            r3 = await mgr.create_asset(db, pid, AssetCreate(asset_id="m3"))
            await mgr.mark_generating(db, pid, r3.id)
            await mgr.set_status(db, pid, r3.id, "cancelled")
            await db.commit()
        await sync_assets_mirror(pid)
        async with SessionLocal() as db:
            latest = await _latest_sb(db, pid)
            specs = {a["asset_id"]: a for a in
                     latest.storyboard_json["scenes"][0]["shots"][0]["assets"]}
            assert specs["m2"]["status"] == "failed" and specs["m2"]["ref"] is None
            # AssetSpec.status 无 cancelled 值 → 映射为 pending
            assert specs["m3"]["status"] == "pending" and specs["m3"]["ref"] is None


class TestM33Api:
    """扫描端点与手动上传端点。"""

    async def test_scan_endpoint(self, asset_env):
        pid = await _make_project()
        await _save_sb(pid, _storyboard([[_spec("s1", req="R")]]))
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(f"/api/v1/projects/{pid}/assets/scan")
            assert r.status_code == 200
            body = r.json()
            assert body["created"] == 1
            assert body["items"][0]["asset_id"] == "s1"
            r2 = await client.post(f"/api/v1/projects/{pid}/assets/scan")
            assert r2.status_code == 200 and r2.json()["created"] == 0
            r404 = await client.post("/api/v1/projects/nope/assets/scan")
            assert r404.status_code == 404

    async def test_upload_endpoint(self, asset_env):
        pid = await _make_project()
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                f"/api/v1/projects/{pid}/assets", json={"asset_id": "up1"})
            assert created.status_code == 201
            aid = created.json()["id"]
            r = await client.put(
                f"/api/v1/assets/{aid}/file",
                files={"file": ("pic.png", PNG_1X1, "image/png")},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["status"] == "ready"
            assert body["provider"] == "manual-upload"
            # 非法扩展名 → 400（PathSafetyError 翻译）
            bad = await client.put(
                f"/api/v1/assets/{aid}/file",
                files={"file": ("evil.exe", b"x", "application/octet-stream")},
            )
            assert bad.status_code == 400
            # 不存在素材 → 404
            missing = await client.put(
                "/api/v1/assets/nope/file",
                files={"file": ("pic.png", PNG_1X1, "image/png")},
            )
            assert missing.status_code == 404
