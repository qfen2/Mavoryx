import itertools
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.aspect import ASPECT_VALUES, parse_aspect


class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    topic: str = Field(min_length=1, max_length=500)
    description: str | None = None
    target_duration: int = Field(default=60, ge=10, le=1800)


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    topic: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = None
    target_duration: int | None = Field(default=None, ge=10, le=1800)
    status: str | None = Field(default=None, max_length=30)


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    topic: str
    description: str | None
    target_duration: int
    status: str
    created_at: datetime
    updated_at: datetime


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    task_type: str
    status: str
    progress: int
    current_step: str | None
    error_message: str | None
    retry_count: int
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime


class AudioConfig(BaseModel):
    """全局音频配置：配乐需求、参考曲目与音效说明。"""

    music_requirement: str | None = None
    music_ref: str | None = None
    sfx_notes: str | None = None


class Camera(BaseModel):
    """镜头语言：景别 / 运镜 / 机位角度。"""

    shot_size: Literal["远景", "全景", "中景", "近景", "特写"] = "中景"
    movement: Literal["固定", "推", "拉", "摇", "移", "跟"] = "固定"
    angle: Literal["平视", "俯视", "仰视", "侧视"] = "平视"


class Animation(BaseModel):
    """画面动效：入场 / 循环 / 出场与缓动曲线。"""

    enter: Literal["none", "fade", "fade-up", "zoom-in", "slide-left"] = "fade"
    loop: Literal["none", "drift", "pulse", "sway"] = "none"
    exit: Literal["none", "fade", "zoom-out"] = "none"
    easing: Literal["linear", "ease-out", "ease-in-out", "spring"] = "ease-out"


class Subtitle(BaseModel):
    """镜头内字幕：in/out 为镜头内相对秒（前端 JSON 字段名 "in"/"out"）。"""

    model_config = ConfigDict(populate_by_name=True)

    text: str
    start_s: float = Field(ge=0, alias="in")
    end_s: float = Field(gt=0, alias="out")
    style: Literal["caption", "emphasis"] = "caption"


class AssetSpec(BaseModel):
    """素材规格：画面/音频素材的生成方式与当前状态。

    generation_method 语义：
    - none: 无需素材（requirement 应为空）
    - undecided: 有素材需求但生成方式未定
    - ai-image / ai-video: 明确由 AI 生成
    - stock / manual: 已有素材（图库 / 人工提供）

    M3 素材生成队列入选规则：`status == "pending" and generation_method
    in ("undecided", "ai-image", "ai-video") and requirement` 非空。
    """

    asset_id: str
    type: Literal["image", "video", "music", "sfx", "footage"] = "image"
    generation_method: Literal[
        "ai-image", "ai-video", "stock", "manual", "undecided", "none"
    ] = "none"
    requirement: str = ""
    status: Literal["pending", "generating", "ready", "failed"] = "pending"
    ref: str | None = None


def _strip_whitespace(text: str) -> str:
    """去除所有空白字符（含全角空格与换行），用于 narration 一致性比较。"""
    return "".join(text.split())


def _camera_from_legacy(value: Any) -> Any:
    """v1 camera 字符串 → v2 Camera 输入：movement 按关键词解析，其余取默认值。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        movement = "固定"
        for keyword in ("推", "拉", "摇", "移", "跟"):
            if keyword in value:
                movement = keyword
                break
        return {"movement": movement}
    return {}


def _assets_from_legacy(value: Any) -> Any:
    """v1 assets(list[str]) → AssetSpec 输入 dict 列表；list[dict] 原样保留。

    v1 字符串素材只说明需求、未定生成方式 → 归一化为 generation_method="undecided"
    （读时归一化自然生效，不批量改写数据库已有行）。
    """
    if not isinstance(value, list):
        return value
    normalized = []
    for index, item in enumerate(value):
        if isinstance(item, str):
            normalized.append({
                "asset_id": f"a{index + 1}",
                "type": "image",
                "generation_method": "undecided",
                "requirement": item,
                "status": "pending",
            })
        else:
            normalized.append(item)
    return normalized


class Shot(BaseModel):
    """镜头：Camera / Animation / Subtitles / Assets 的归属单位。"""

    shot_id: str = Field(min_length=1, max_length=120)
    sequence: int = Field(ge=1)
    duration: float = Field(gt=0)
    narration_segment: str | None = None
    camera: Camera
    animation: Animation
    subtitles: list[Subtitle] = Field(default_factory=list)
    assets: list[AssetSpec] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy(cls, data: Any) -> Any:
        """v1 兼容：camera 字符串与 assets 字符串列表归一化为 v2 形状。"""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if isinstance(data.get("camera"), str):
            data["camera"] = _camera_from_legacy(data["camera"])
        if "assets" in data:
            data["assets"] = _assets_from_legacy(data["assets"])
        return data

    @model_validator(mode="after")
    def validate_subtitles(self):
        for subtitle in self.subtitles:
            if subtitle.end_s <= subtitle.start_s:
                raise ValueError(
                    f"镜头 {self.shot_id} 字幕时间轴非法："
                    f"out({subtitle.end_s}) 必须大于 in({subtitle.start_s})"
                )
            if subtitle.end_s > self.duration:
                raise ValueError(
                    f"镜头 {self.shot_id} 字幕 out({subtitle.end_s}) 超出镜头时长({self.duration})"
                )
        # 字幕重叠（产品决策：默认不允许）——按 in 排序后前一条 out 不得晚于后一条 in。
        ordered = sorted(self.subtitles, key=lambda s: s.start_s)
        for prev, nxt in itertools.pairwise(ordered):
            if prev.end_s > nxt.start_s + 1e-6:
                raise ValueError(
                    f"镜头 {self.shot_id} 字幕时间轴重叠："
                    f"前一条 out({prev.end_s}) 超过后一条 in({nxt.start_s})"
                )
        return self


class Scene(BaseModel):
    """场景：narration 是旁白单一权威；Shot.narration_segment 是其分段。

    场景级 narration_segment 字段已删除（旧数据中的该多余键被 pydantic 忽略，天然兼容）。
    """

    scene_id: str = Field(min_length=1, max_length=100)
    sequence: int = Field(ge=1)
    duration: float = Field(gt=0)
    narration: str
    visual_description: str
    visual_type: Literal[
        "illustration", "diagram", "text", "chart", "footage", "animation"
    ] = "illustration"
    shots: list[Shot] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _normalize_legacy(cls, data: Any) -> Any:
        """v1 兼容：无 shots 的扁平场景合成单镜头，camera/text_overlays/assets 迁移。"""
        if not isinstance(data, dict) or data.get("shots"):
            return data
        data = dict(data)
        duration = data.get("duration") or 0
        overlays = data.get("text_overlays")
        if isinstance(overlays, list) and overlays:
            segment = duration / len(overlays)
            subtitles = [
                {"text": text, "in": index * segment, "out": (index + 1) * segment, "style": "caption"}
                for index, text in enumerate(overlays)
            ]
        else:
            subtitles = [{"text": data.get("narration") or "", "in": 0, "out": duration, "style": "caption"}]
        data["shots"] = [{
            "shot_id": f"{data.get('scene_id', 'scene')}-shot1",
            "sequence": 1,
            "duration": duration,
            "narration_segment": None,
            "camera": _camera_from_legacy(data.get("camera")),
            "animation": {},
            "subtitles": subtitles,
            "assets": _assets_from_legacy(data.get("assets") or []),
        }]
        return data

    @model_validator(mode="after")
    def validate_narration_segments(self):
        """当所有 shots 都有非空 narration_segment 时，拼接必须等于场景 narration。

        部分 shots 缺 segment → 不校验（宽松策略，兼容旧数据 / 无分段用法）。
        """
        ordered = sorted(self.shots, key=lambda shot: shot.sequence)
        segments = [str(shot.narration_segment or "") for shot in ordered]
        if segments and all(str(shot.narration_segment or "").strip() for shot in ordered):
            joined = "".join(segments)
            if _strip_whitespace(joined) != _strip_whitespace(self.narration):
                raise ValueError(
                    f"场景 {self.scene_id} 镜头 narration_segment 拼接结果与 narration 不一致："
                    f"拼接={joined!r}，narration={self.narration!r}"
                )
        return self


class Storyboard(BaseModel):
    title: str = Field(min_length=1)
    total_duration: float = Field(gt=0)
    aspect_ratio: str | None = None
    audio: AudioConfig | None = None
    scenes: list[Scene] = Field(min_length=1)

    @field_validator("aspect_ratio")
    @classmethod
    def _validate_aspect_ratio(cls, value: str | None) -> str | None:
        """画幅校验：接受规范值及等价写法（斜杠 / x / 空格 / 全角冒号），非法值拒绝。

        None 在 schema 层允许（project description 对 validator 不可见），
        统一默认逻辑放在消费方：渲染 / 生成 / 读取时用 aspect.normalize_aspect 兜底。
        """
        if value is None:
            return None
        normalized = parse_aspect(value)
        if normalized is None:
            raise ValueError(
                f"aspect_ratio 非法：{value!r}（只接受 {'/'.join(ASPECT_VALUES)} 及等价写法）"
            )
        return normalized

    @model_validator(mode="after")
    def validate_duration_and_sequence(self):
        total = 0.0
        for scene in self.scenes:
            shot_total = sum(shot.duration for shot in scene.shots)
            if abs(shot_total - scene.duration) > 0.15:
                raise ValueError(
                    f"场景 {scene.scene_id} 镜头时长之和 {shot_total:.2f}s "
                    f"与场景时长 {scene.duration:.2f}s 不一致"
                )
            shot_sequences = [shot.sequence for shot in scene.shots]
            if len(shot_sequences) != len(set(shot_sequences)):
                raise ValueError(f"场景 {scene.scene_id} 内 shot sequence 不允许重复")
            total += scene.duration
        if abs(total - self.total_duration) > 0.15:
            raise ValueError(
                f"场景时长之和 {total:.2f}s 与 total_duration "
                f"{self.total_duration:.2f}s 不一致"
            )
        sequences = [scene.sequence for scene in self.scenes]
        if len(sequences) != len(set(sequences)):
            raise ValueError("scene sequence 不允许重复")
        scene_ids = [scene.scene_id for scene in self.scenes]
        if len(scene_ids) != len(set(scene_ids)):
            raise ValueError("scene_id 不允许重复")
        return self


class StoryboardSave(BaseModel):
    storyboard: Storyboard


class GenerateRequest(BaseModel):
    topic: str | None = Field(default=None, min_length=1, max_length=500)
    target_duration: int | None = Field(default=None, ge=10, le=1800)
