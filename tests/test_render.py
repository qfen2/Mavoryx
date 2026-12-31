import os
from pathlib import Path

# Must be set before importing app modules because the async engine is created at import time.
TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient

from app.db import Base, engine
from app.main import app
from app.schemas import Storyboard
from app.services.aspect import aspect_to_size
from app.services.render_service import RenderService, render_output_path
from app.services.renderers.hyperframes import (
    resolve_resolution,
    shot_progress,
)

# v1 扁平结构，经 pydantic 归一化为 v2 后交给渲染器（渲染器只消费 v2 形状）。
STORYBOARD = Storyboard.model_validate({
    "title": "黑洞是什么",
    "total_duration": 6,
    "scenes": [
        {
            "scene_id": "scene_01",
            "sequence": 1,
            "duration": 3,
            "narration": "黑洞是引力极强的致密天体，连光都无法从中逃脱。",
            "visual_description": "深空中的黑色天体与发光吸积盘",
            "visual_type": "illustration",
            "camera": None,
            "text_overlays": [],
            "assets": [],
        },
        {
            "scene_id": "scene_02",
            "sequence": 2,
            "duration": 3,
            "narration": "它由大质量恒星在生命末期坍缩形成。",
            "visual_description": "恒星坍缩过程示意",
            "visual_type": "diagram",
            "camera": None,
            "text_overlays": [],
            "assets": [],
        },
    ],
}).model_dump(by_alias=True)


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


@pytest.mark.asyncio
async def test_render_subtitle_card_pipeline(tmp_path):
    events: list[tuple[int, str]] = []

    async def on_progress(progress: int, step: str):
        events.append((progress, step))

    output = tmp_path / "video.mp4"
    service = RenderService()
    result = await service.render(STORYBOARD, output, on_progress=on_progress)

    assert output.is_file()
    assert output.stat().st_size > 0
    assert result["scenes"] == 2
    # v1 扁平输入归一化后：每个场景合成 1 个镜头
    assert result["shots"] == 2
    assert result["duration"] == pytest.approx(6)
    # v1 输入无 aspect_ratio → 渲染统一兜底默认 9:16
    assert (result["width"], result["height"]) == aspect_to_size("9:16")
    # 任务进度推进逻辑：镜头循环 20→90，最后进入合成阶段
    assert events[0] == (20, "渲染镜头 1/2")
    assert events[1] == (55, "渲染镜头 2/2")
    assert events[-1] == (90, "合成视频片段")
    assert [p for p, _ in events] == sorted(p for p, _ in events)


def test_shot_progress_mapping():
    assert shot_progress(0, 1) == 20
    assert shot_progress(0, 6) == 20
    assert shot_progress(3, 6) == 55
    assert shot_progress(6, 6) == 90
    assert shot_progress(100, 1) == 90


def test_resolve_resolution():
    assert resolve_resolution({"aspect_ratio": "9:16"}) == (1080, 1920)
    assert resolve_resolution({"aspect_ratio": "4:3"}) == (1440, 1080)
    # 等价写法（斜杠）经 normalize_aspect 归一化
    assert resolve_resolution({"aspect_ratio": "16/9"}) == (1920, 1080)
    # None/缺省 → 统一默认 9:16；description 不再参与解析（fallback 已上移到生成阶段）
    assert resolve_resolution({}, None) == (1080, 1920)
    assert resolve_resolution({}, "横屏，画面比例 16:9") == (1080, 1920)


def test_render_output_path_convention():
    path = render_output_path("abc")
    assert path.name == "abc.mp4"
    assert path.parent.name == "renders"
    assert path.parent.parent.name == "data"


@pytest.mark.asyncio
async def test_render_and_video_routes_validation():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        render_missing = await client.post("/api/v1/projects/00000000-0000-0000-0000-000000000000/render")
        assert render_missing.status_code == 404

        created = await client.post(
            "/api/v1/projects",
            json={"title": "渲染测试", "topic": "黑洞是什么", "target_duration": 60},
        )
        project_id = created.json()["id"]

        render_no_storyboard = await client.post(f"/api/v1/projects/{project_id}/render")
        assert render_no_storyboard.status_code == 400

        video_missing = await client.get(f"/api/v1/projects/{project_id}/video")
        assert video_missing.status_code == 404


@pytest.mark.asyncio
async def test_render_task_pipeline_completes(tmp_path, monkeypatch):
    """渲染分支端到端：run_generation(render) 应产出 mp4 并把任务推进到 100。"""
    from app.db import SessionLocal
    from app.models import GenerationTask, Project, StoryboardVersion
    from app.services import generation as generation_module

    output = tmp_path / "pipeline.mp4"
    monkeypatch.setattr(generation_module.RenderService, "render_project",
                        lambda self, project_id, storyboard, *, description=None, on_progress=None,
                        asset_files=None:
                        _fake_render(storyboard, output, on_progress))

    async def _fake_render(storyboard, out, on_progress):
        if on_progress:
            await on_progress(20, "渲染场景 1/2")
            await on_progress(55, "渲染场景 2/2")
            await on_progress(90, "合成视频片段")
        out.write_bytes(b"fake-mp4")
        return {"output_path": str(out)}

    async with SessionLocal() as db:
        project = Project(title="管线测试", topic="黑洞", target_duration=60)
        db.add(project)
        await db.flush()
        db.add(StoryboardVersion(project_id=project.id, version=1, storyboard_json=STORYBOARD))
        task = GenerationTask(project_id=project.id, task_type="render")
        db.add(task)
        await db.commit()
        task_id = task.id

    await generation_module.run_generation(task_id)

    async with SessionLocal() as db:
        final = await db.get(GenerationTask, task_id)
        assert final.status == "completed"
        assert final.progress == 100
        assert final.current_step == "已完成"
        assert final.error_message is None
    assert output.read_bytes() == b"fake-mp4"
