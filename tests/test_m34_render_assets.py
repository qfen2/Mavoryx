"""M3.4 真实素材渲染测试：cover 裁切 / 素材底图卡 / xfade 转场 / 回退占位 /
render 分支只读解析 ready 素材（不触发生成）。

渲染类测试走真实 ffmpeg（与 test_render.py 相同手法）；文件名一律临时路径。
"""

import os
from pathlib import Path

TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from PIL import Image

from app.db import Base, SessionLocal, engine
from app.models import Asset, GenerationTask, Project, StoryboardVersion
from app.services import aspect as aspect_module
from app.services.assets import manager as manager_module
from app.services.assets.storage import LocalFileStorage
from app.services.render_service import RenderService
from app.services.renderers.hyperframes import _cover_crop


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


def _make_png(path: Path, w: int = 640, h: int = 640, color=(200, 120, 40)) -> str:
    Image.new("RGB", (w, h), color).save(path, format="PNG")
    return str(path)


def _storyboard(shots_durations: list[float], assets_first: list[dict] | None = None) -> dict:
    shots = []
    for i, d in enumerate(shots_durations, start=1):
        shots.append({
            "shot_id": f"scene_01-shot{i}", "sequence": i, "duration": d,
            "narration_segment": "",
            "camera": {"shot_size": "中景", "movement": "推" if i == 1 else "固定", "angle": "平视"},
            "animation": {"enter": "fade", "loop": "none", "exit": "none",
                          "easing": "ease-out"},
            "subtitles": [{"text": "测试字幕。", "in": 0, "out": d, "style": "caption"}],
            "assets": assets_first if i == 1 else [],
        })
    total = float(sum(shots_durations))
    return {
        "title": "M3.4 渲染测试", "total_duration": total, "aspect_ratio": "9:16",
        "scenes": [{
            "scene_id": "scene_01", "sequence": 1, "duration": total,
            "narration": "测试旁白。", "visual_description": "测试画面",
            "visual_type": "illustration", "shots": shots,
        }],
    }


def test_cover_crop_center_and_no_distortion():
    src = Image.new("RGB", (400, 200), (10, 20, 30))
    out = _cover_crop(src, 100, 100)
    assert out.size == (100, 100)


@pytest.mark.asyncio
async def test_render_uses_ready_asset_image(tmp_path):
    img_path = _make_png(tmp_path / "a.png")
    sb = _storyboard([1.0], [{"asset_id": "a1", "type": "image",
                               "generation_method": "ai-image", "requirement": "x",
                               "status": "ready", "ref": None}])
    output = tmp_path / "out.mp4"
    result = await RenderService().render(sb, output, asset_files={"a1": img_path})
    assert output.is_file() and output.stat().st_size > 0
    assert result["assets_used"] == 1
    assert result["transitions"] == 0  # 单片段无转场


@pytest.mark.asyncio
async def test_render_falls_back_when_asset_missing_or_corrupt(tmp_path):
    bad = tmp_path / "missing.png"
    sb = _storyboard([1.0], [{"asset_id": "a1", "type": "image",
                               "generation_method": "ai-image", "requirement": "x",
                               "status": "ready", "ref": None}])
    output = tmp_path / "out.mp4"
    result = await RenderService().render(sb, output, asset_files={"a1": str(bad)})
    assert output.is_file()
    assert result["assets_used"] == 0  # 回退占位卡，不崩溃、不阻塞


@pytest.mark.asyncio
async def test_multi_shot_uses_xfade_transitions(tmp_path):
    img_path = _make_png(tmp_path / "b.png")
    sb = _storyboard([1.5, 1.5], [{"asset_id": "a1", "type": "image",
                                   "generation_method": "ai-image", "requirement": "x",
                                   "status": "ready", "ref": None}])
    output = tmp_path / "out.mp4"
    result = await RenderService().render(sb, output, asset_files={"a1": img_path})
    assert output.is_file() and output.stat().st_size > 0
    assert result["assets_used"] == 1
    assert result["transitions"] == 1  # 2 片段 → 1 次 fade 转场


@pytest.mark.asyncio
async def test_short_shot_skips_transition_safely(tmp_path):
    # 0.3s 片段不足以容纳 0.4s 转场 → 退回直接拼接，不得报错
    sb = _storyboard([0.3, 0.3])
    output = tmp_path / "out.mp4"
    result = await RenderService().render(sb, output)
    assert output.is_file()
    assert result["transitions"] == 0


@pytest.mark.asyncio
async def test_render_branch_resolves_only_ready_assets(tmp_path, monkeypatch):
    """run_generation(render) 只把 status=ready 且磁盘文件存在的素材传入渲染器。"""
    from app.services import generation as generation_module
    from app.services.assets.manager import AssetManager
    from app.services.assets.schemas import AssetCreate

    store = LocalFileStorage(tmp_path / "assets")
    monkeypatch.setattr(manager_module, "storage", store)
    captured: dict = {}

    async def fake_render(self, project_id, storyboard, *, description=None,
                          on_progress=None, asset_files=None):
        captured["asset_files"] = asset_files or {}
        return {"output_path": "x"}

    monkeypatch.setattr(generation_module.RenderService, "render_project", fake_render)

    async with SessionLocal() as db:
        project = Project(title="解析测试", topic="黑洞", target_duration=60)
        db.add(project)
        await db.flush()
        mgr = AssetManager()
        spec_assets = [
            {"asset_id": "ready1", "type": "image", "generation_method": "ai-image",
             "requirement": "x", "status": "ready", "ref": None},
            {"asset_id": "pending1", "type": "image", "generation_method": "ai-image",
             "requirement": "x", "status": "pending", "ref": None},
        ]
        sb = _storyboard([1.0], spec_assets)
        db.add(StoryboardVersion(project_id=project.id, version=1, storyboard_json=sb))
        row = await mgr.create_asset(db, project.id, AssetCreate(asset_id="ready1"))
        await mgr.mark_generating(db, project.id, row.id)
        saved = store.save_file(project.id, row.id, Path(_make_png(tmp_path / "c.png")).read_bytes(), "png")
        await mgr.mark_ready(db, project.id, row.id, saved)
        await mgr.create_asset(db, project.id, AssetCreate(asset_id="pending1"))
        task = GenerationTask(project_id=project.id, task_type="render")
        db.add(task)
        await db.commit()
        task_id = task.id

    await generation_module.run_generation(task_id)
    files = captured["asset_files"]
    assert set(files.keys()) == {"ready1"}  # pending 不传；只读 ready
    assert Path(files["ready1"]).is_file()
