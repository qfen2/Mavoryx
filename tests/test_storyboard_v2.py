import copy
import os
import subprocess
from pathlib import Path

# Must be set before importing app modules because the async engine is created at import time.
TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.db import Base, engine
from app.main import app
from app.schemas import AssetSpec, Storyboard


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)

# 2 场景 × 2 镜头的完整 v2 结构，覆盖 camera/animation/subtitles/assets/audio，
# 运镜覆盖 推/拉/摇/跟（移 由 v1 归一化与表达式分支覆盖）。
V2_STORYBOARD = {
    "title": "黑洞是什么",
    "total_duration": 4.0,
    "aspect_ratio": "16:9",
    "audio": {
        "music_requirement": "深空氛围配乐",
        "music_ref": None,
        "sfx_notes": "吸积盘低频嗡鸣",
    },
    "scenes": [
        {
            "scene_id": "scene_01",
            "sequence": 1,
            "duration": 2.0,
            "narration": "黑洞是引力极强的致密天体，连光都无法逃脱。",
            "visual_description": "深空中的黑色天体与发光吸积盘",
            "visual_type": "illustration",
            "shots": [
                {
                    "shot_id": "scene_01-shot1",
                    "sequence": 1,
                    "duration": 1.0,
                    "narration_segment": "黑洞是引力极强的致密天体，",
                    "camera": {"shot_size": "远景", "movement": "推", "angle": "平视"},
                    "animation": {"enter": "fade", "loop": "drift", "exit": "none", "easing": "ease-out"},
                    "subtitles": [
                        {"text": "黑洞是引力极强的致密天体", "in": 0, "out": 1.0, "style": "caption"},
                    ],
                    "assets": [
                        {
                            "asset_id": "a1",
                            "type": "image",
                            "generation_method": "ai-image",
                            "requirement": "深空中的黑色天体与发光吸积盘插画",
                            "status": "pending",
                            "ref": None,
                        },
                    ],
                },
                {
                    "shot_id": "scene_01-shot2",
                    "sequence": 2,
                    "duration": 1.0,
                    "narration_segment": "连光都无法逃脱。",
                    "camera": {"shot_size": "特写", "movement": "拉", "angle": "平视"},
                    "animation": {},
                    "subtitles": [
                        {"text": "连光都无法逃脱", "in": 0.2, "out": 0.9},
                    ],
                    "assets": [],
                },
            ],
        },
        {
            "scene_id": "scene_02",
            "sequence": 2,
            "duration": 2.0,
            "narration": "它由大质量恒星在生命末期坍缩形成。",
            "visual_description": "恒星坍缩过程示意",
            "visual_type": "diagram",
            "shots": [
                {
                    "shot_id": "scene_02-shot1",
                    "sequence": 1,
                    "duration": 1.2,
                    "narration_segment": "它由大质量恒星在生命末期坍缩形成。",
                    "camera": {"shot_size": "全景", "movement": "摇", "angle": "侧视"},
                    "animation": {"enter": "fade-up"},
                    "subtitles": [
                        {"text": "大质量恒星在生命末期", "in": 0, "out": 1.0, "style": "emphasis"},
                    ],
                    "assets": [],
                },
                {
                    "shot_id": "scene_02-shot2",
                    "sequence": 2,
                    "duration": 0.8,
                    "narration_segment": None,
                    "camera": {"shot_size": "近景", "movement": "跟", "angle": "俯视"},
                    "animation": {},
                    "subtitles": [
                        {"text": "坍缩成黑洞", "in": 0, "out": 0.8},
                    ],
                    "assets": [],
                },
            ],
        },
    ],
}

# v1 扁平结构：无 shots、camera 是字符串、text_overlays/assets 是 str 列表。
V1_STORYBOARD = {
    "title": "黑洞是什么",
    "total_duration": 6,
    "scenes": [
        {
            "scene_id": "scene_01",
            "sequence": 1,
            "duration": 3,
            "narration": "黑洞是引力极强的致密天体。",
            "visual_description": "深空中的黑色天体",
            "visual_type": "illustration",
            "camera": "缓慢推近",
            "text_overlays": ["黑洞", "引力"],
            "assets": ["黑洞插画"],
        },
        {
            "scene_id": "scene_02",
            "sequence": 2,
            "duration": 3,
            "narration": "它由大质量恒星坍缩形成。",
            "visual_description": "恒星坍缩过程",
            "visual_type": "diagram",
            "camera": None,
            "text_overlays": [],
            "assets": [],
        },
    ],
}


def test_v2_full_structure_validates():
    storyboard = Storyboard.model_validate(V2_STORYBOARD)
    assert storyboard.aspect_ratio == "16:9"
    assert storyboard.audio is not None
    assert storyboard.audio.music_requirement == "深空氛围配乐"
    assert storyboard.audio.sfx_notes == "吸积盘低频嗡鸣"
    assert len(storyboard.scenes) == 2
    for scene in storyboard.scenes:
        assert len(scene.shots) == 2
        # 每个场景 shots 时长和 == scene.duration（校验通过即未抛错）
        assert sum(shot.duration for shot in scene.shots) == pytest.approx(scene.duration)

    shot = storyboard.scenes[0].shots[0]
    assert shot.camera.shot_size == "远景"
    assert shot.camera.movement == "推"
    assert shot.animation.enter == "fade"
    assert shot.animation.loop == "drift"
    assert shot.subtitles[0].text == "黑洞是引力极强的致密天体"
    assert shot.subtitles[0].start_s == 0
    assert shot.subtitles[0].end_s == pytest.approx(1.0)
    assert isinstance(shot.assets[0], AssetSpec)
    assert shot.assets[0].generation_method == "ai-image"
    assert shot.assets[0].requirement == "深空中的黑色天体与发光吸积盘插画"

    # 序列化使用别名：前端 JSON 里的字幕时间轴字段是 "in"/"out"
    dumped = storyboard.model_dump(by_alias=True)
    subtitle = dumped["scenes"][0]["shots"][0]["subtitles"][0]
    assert subtitle["in"] == 0
    assert subtitle["out"] == pytest.approx(1.0)
    assert "start_s" not in subtitle and "end_s" not in subtitle


def test_v2_shot_duration_sum_mismatch_rejected():
    invalid = copy.deepcopy(V2_STORYBOARD)
    invalid["scenes"][0]["shots"][0]["duration"] = 1.5  # 镜头时长和 2.5 != 场景时长 2.0
    with pytest.raises(ValidationError):
        Storyboard.model_validate(invalid)


def test_v2_subtitle_out_beyond_shot_duration_rejected():
    invalid = copy.deepcopy(V2_STORYBOARD)
    invalid["scenes"][0]["shots"][1]["subtitles"][0]["out"] = 5.0  # 镜头时长仅 1.0
    with pytest.raises(ValidationError):
        Storyboard.model_validate(invalid)


def test_v2_aspect_ratio_invalid_rejected():
    invalid = copy.deepcopy(V2_STORYBOARD)
    invalid["aspect_ratio"] = "21:9"
    with pytest.raises(ValidationError):
        Storyboard.model_validate(invalid)


def test_v2_aspect_ratio_equivalents_roundtrip():
    """三种画幅 + 等价写法：校验通过且往返序列化输出规范值。"""
    for raw, normalized in [
        ("16:9", "16:9"), ("16/9", "16:9"), (" 16 : 9 ", "16:9"),
        ("9:16", "9:16"), ("1:1", "1:1"), ("4:3", "4:3"),
    ]:
        data = copy.deepcopy(V2_STORYBOARD)
        data["aspect_ratio"] = raw
        storyboard = Storyboard.model_validate(data)
        assert storyboard.aspect_ratio == normalized
        assert storyboard.model_dump(by_alias=True)["aspect_ratio"] == normalized


def test_v2_aspect_ratio_none_allowed():
    """schema 层 None 允许；默认逻辑由消费方 normalize_aspect 兜底。"""
    storyboard = Storyboard.model_validate(V1_STORYBOARD)
    assert storyboard.aspect_ratio is None


def test_v2_narration_segments_mismatch_rejected():
    """所有 shots 都有 segment 时，拼接必须等于 scene.narration。"""
    invalid = copy.deepcopy(V2_STORYBOARD)
    invalid["scenes"][0]["shots"][0]["narration_segment"] = "黑洞是致密天体，"
    with pytest.raises(ValidationError):
        Storyboard.model_validate(invalid)


def test_v2_narration_segments_partial_missing_allowed():
    """部分 shots 缺 segment → 不校验（V2 fixture 的 scene_02 即该形态）。"""
    storyboard = Storyboard.model_validate(V2_STORYBOARD)
    assert storyboard.scenes[1].shots[1].narration_segment is None


def test_v2_narration_segments_whitespace_insensitive():
    """拼接一致性比较忽略空白字符。"""
    data = copy.deepcopy(V2_STORYBOARD)
    data["scenes"][0]["shots"][0]["narration_segment"] = " 黑洞是引力极强的致密天体，"
    data["scenes"][0]["narration"] = "黑洞是引力极强的致密天体， 连光都无法逃脱。"
    storyboard = Storyboard.model_validate(data)
    assert storyboard.scenes[0].shots[0].narration_segment == " 黑洞是引力极强的致密天体，"


def test_v2_scene_level_narration_segment_dropped():
    """场景级 narration_segment 已删除：旧数据中的多余键被忽略，输出不含该字段。"""
    data = copy.deepcopy(V2_STORYBOARD)
    data["scenes"][0]["narration_segment"] = "旧字段"
    storyboard = Storyboard.model_validate(data)
    dumped_scene = storyboard.model_dump(by_alias=True)["scenes"][0]
    assert "narration_segment" not in dumped_scene


def test_v2_subtitle_overlap_rejected():
    invalid = copy.deepcopy(V2_STORYBOARD)
    invalid["scenes"][0]["shots"][0]["subtitles"] = [
        {"text": "第一句", "in": 0, "out": 0.6},
        {"text": "第二句", "in": 0.4, "out": 1.0},
    ]
    with pytest.raises(ValidationError):
        Storyboard.model_validate(invalid)


def test_v2_subtitle_adjacent_allowed():
    """前后相接（out == 后一条 in）不算重叠。"""
    valid = copy.deepcopy(V2_STORYBOARD)
    valid["scenes"][0]["shots"][0]["subtitles"] = [
        {"text": "第一句", "in": 0, "out": 0.5},
        {"text": "第二句", "in": 0.5, "out": 1.0},
    ]
    storyboard = Storyboard.model_validate(valid)
    assert len(storyboard.scenes[0].shots[0].subtitles) == 2


def test_v1_legacy_normalizes_to_v2():
    storyboard = Storyboard.model_validate(V1_STORYBOARD)
    assert storyboard.audio is None
    assert storyboard.aspect_ratio is None
    scene_01, scene_02 = storyboard.scenes

    # 无 shots → 合成单镜头
    assert len(scene_01.shots) == 1
    shot = scene_01.shots[0]
    assert shot.shot_id == "scene_01-shot1"
    assert shot.sequence == 1
    assert shot.duration == 3
    assert shot.narration_segment is None
    # camera 字符串 → 关键词解析，shot_size/angle 取默认值
    assert shot.camera.movement == "推"
    assert shot.camera.shot_size == "中景"
    assert shot.camera.angle == "平视"

    # text_overlays → 并入 subtitles，时间均分场景时长
    assert [subtitle.text for subtitle in shot.subtitles] == ["黑洞", "引力"]
    assert shot.subtitles[0].start_s == 0
    assert shot.subtitles[0].end_s == pytest.approx(1.5)
    assert shot.subtitles[1].start_s == pytest.approx(1.5)
    assert shot.subtitles[1].end_s == pytest.approx(3.0)
    assert all(subtitle.style == "caption" for subtitle in shot.subtitles)

    # assets(list[str]) → AssetSpec；v1 字符串只说明需求、未定生成方式 → undecided
    assert len(shot.assets) == 1
    assert isinstance(shot.assets[0], AssetSpec)
    assert shot.assets[0].asset_id == "a1"
    assert shot.assets[0].type == "image"
    assert shot.assets[0].generation_method == "undecided"
    assert shot.assets[0].requirement == "黑洞插画"
    assert shot.assets[0].status == "pending"

    # 无 text_overlays → 旁白兜底字幕；camera None → 默认固定
    fallback_shot = scene_02.shots[0]
    assert fallback_shot.shot_id == "scene_02-shot1"
    assert fallback_shot.subtitles[0].text == scene_02.narration
    assert fallback_shot.subtitles[0].start_s == 0
    assert fallback_shot.subtitles[0].end_s == pytest.approx(3.0)
    assert fallback_shot.camera.movement == "固定"


@pytest.mark.asyncio
async def test_render_service_consumes_v2(tmp_path):
    from app.services.render_service import RenderService

    output = tmp_path / "v2.mp4"
    result = await RenderService().render(V2_STORYBOARD, output)

    assert output.is_file()
    assert output.stat().st_size > 0
    assert result["scenes"] == 2
    assert result["shots"] == 4
    assert result["duration"] == pytest.approx(V2_STORYBOARD["total_duration"])
    assert (result["width"], result["height"]) == (1920, 1080)

    # ffprobe 实测成片时长：M3.4 起多片段间 xfade(fade) 转场各重叠 0.4s，
    # 故成片时长 = total_duration - (镜头数 - 1) * 0.4
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(output)],
        capture_output=True, text=True, check=True,
    )
    expected = V2_STORYBOARD["total_duration"] - (result["shots"] - 1) * 0.4
    assert float(probe.stdout.strip()) == pytest.approx(expected, abs=0.2)


@pytest.mark.asyncio
async def test_api_put_v1_get_v2():
    """PUT 接受 v1 扁平结构并归一化持久化为 v2；GET 一律返回合法 v2 形状。"""
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        created = await client.post(
            "/api/v1/projects",
            json={"title": "兼容测试", "topic": "黑洞是什么", "target_duration": 60},
        )
        assert created.status_code == 201
        project_id = created.json()["id"]

        saved = await client.put(
            f"/api/v1/projects/{project_id}/storyboard",
            json={"storyboard": V1_STORYBOARD},
        )
        assert saved.status_code == 200
        storyboard = saved.json()["storyboard"]
        assert storyboard["audio"] is None
        scene_01 = storyboard["scenes"][0]
        assert len(scene_01["shots"]) == 1
        shot = scene_01["shots"][0]
        assert shot["shot_id"] == "scene_01-shot1"
        assert shot["camera"]["movement"] == "推"
        assert shot["subtitles"][0]["in"] == 0
        assert shot["assets"][0]["asset_id"] == "a1"

        fetched = await client.get(f"/api/v1/projects/{project_id}/storyboard")
        assert fetched.status_code == 200
        # GET 再次返回合法 v2 形状；aspect_ratio 为 None 时读时归一化填充默认 9:16
        assert storyboard["aspect_ratio"] is None  # PUT 响应保留存储原值
        expected = copy.deepcopy(storyboard)
        expected["aspect_ratio"] = "9:16"
        assert fetched.json()["storyboard"] == expected
