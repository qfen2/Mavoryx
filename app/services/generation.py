import asyncio
import re
from datetime import datetime, timezone
from sqlalchemy import select, func, desc
from sqlalchemy.exc import IntegrityError
from app.db import SessionLocal
from app.models import Project, GenerationTask, GeneratedContent, StoryboardVersion
from app.schemas import Storyboard
from app.services.aspect import normalize_aspect, parse_aspect
from app.services.llm import complete_json
from app.services.render_service import RenderService

def utcnow():
    return datetime.now(timezone.utc)


class VersionConflictError(RuntimeError):
    """分镜版本写入唯一约束冲突：重试后仍拿不到可用版本号。"""


async def save_storyboard_version(db, project_id: str, storyboard_json: dict) -> StoryboardVersion:
    """插入新分镜版本（version = max+1）；唯一冲突时重取 max+1 重试，最多 3 次。

    仍失败抛 VersionConflictError：routes 层转 409，任务层转为失败状态。
    """
    for _ in range(3):
        current = await db.scalar(select(func.max(StoryboardVersion.version)).where(
            StoryboardVersion.project_id == project_id
        ))
        row = StoryboardVersion(project_id=project_id, version=(current or 0) + 1,
                                storyboard_json=storyboard_json)
        db.add(row)
        try:
            await db.commit()
            await db.refresh(row)
            return row
        except IntegrityError:
            await db.rollback()
    raise VersionConflictError("版本冲突，请重试")


def resolve_project_aspect(description: str | None) -> str:
    """项目画幅解析：description 里「视频比例：…」可解析则用之，否则统一默认 9:16。

    （Project 模型当前无 aspect_ratio 字段，description 是唯一的项目级画幅来源；
    该值在生成分镜时显式注入 prompt 并持久化进 storyboard_json。）
    """
    if description:
        match = re.search(r"视频比例[：:]\s*([^\s,，。;；、]+)", description)
        if match:
            parsed = parse_aspect(match.group(1))
            if parsed:
                return parsed
    return normalize_aspect(None)

async def set_task(task_id: str, **values):
    async with SessionLocal() as db:
        task = await db.get(GenerationTask, task_id)
        if task:
            for key, value in values.items():
                setattr(task, key, value)
            await db.commit()

async def run_generation(task_id: str):
    async with SessionLocal() as db:
        task = await db.get(GenerationTask, task_id)
        if not task or task.status == "cancelled":
            return
        project = await db.get(Project, task.project_id)
        if not project:
            await set_task(task_id, status="failed", error_message="项目不存在")
            return
        project_data = {
            "id": project.id, "title": project.title, "topic": project.topic,
            "description": project.description, "duration": project.target_duration,
            "task_type": task.task_type,
        }
        task.status = "processing"
        task.progress = 5
        task.current_step = "准备生成参数"
        task.started_at = utcnow()
        await db.commit()

    try:
        if task.task_type == "content":
            await set_task(task_id, progress=20, current_step="生成知识提纲与旁白")
            result, model, usage = await complete_json(
                "你是一名严谨的中文科普内容策划。只返回 JSON，不要 Markdown。"
                "结构必须包含 title, research_outline(数组), key_points(数组), "
                "explanation_logic(数组), narration(字符串), estimated_duration(数字), "
                "fact_check_notes(数组)。不要编造来源；不确定的事实放入 fact_check_notes。",
                f"请为以下视频项目生成内容：{project_data}",
            )
            required = ["title", "research_outline", "key_points", "explanation_logic", "narration"]
            missing = [k for k in required if k not in result]
            if missing:
                raise ValueError(f"内容结果缺少字段：{', '.join(missing)}")
            async with SessionLocal() as db:
                db.add(GeneratedContent(project_id=project_data["id"], task_id=task_id,
                                        content_json=result, model=model, token_usage=usage))
                await db.commit()
        elif task.task_type == "storyboard":
            async with SessionLocal() as db:
                latest = await db.scalar(select(GeneratedContent).where(
                    GeneratedContent.project_id == project_data["id"]
                ).order_by(GeneratedContent.created_at.desc()).limit(1))
            if not latest:
                raise ValueError("请先完成知识内容生成，再生成分镜。")
            aspect = resolve_project_aspect(project_data["description"])
            await set_task(task_id, progress=20, current_step="根据旁白生成分镜")
            result, model, usage = await complete_json(
                "你是专业科普视频分镜师。只返回 JSON，输出 v2 分层分镜结构："
                f'{{"title":"", "total_duration":60, "aspect_ratio":"{aspect}",'
                '"audio":{"music_requirement":"", "music_ref":null, "sfx_notes":""},'
                '"scenes":[{"scene_id":"scene_01", "sequence":1, "duration":10,'
                '"narration":"", "visual_description":"", "visual_type":"illustration",'
                '"shots":[{"shot_id":"scene_01-shot1", "sequence":1, "duration":10,'
                '"narration_segment":"",'
                '"camera":{"shot_size":"中景", "movement":"固定", "angle":"平视"},'
                '"animation":{"enter":"fade", "loop":"none", "exit":"none", "easing":"ease-out"},'
                '"subtitles":[{"text":"", "in":0, "out":10, "style":"caption"}],'
                '"assets":[{"asset_id":"a1", "type":"image", "generation_method":"ai-image",'
                '"requirement":"", "status":"pending", "ref":null}]}]}]}。'
                f"画幅（aspect_ratio 字段必须使用此值，不得更改）：{aspect}。"
                "硬性约束：每场景 1-3 个镜头；每个场景的 shots 时长之和必须等于该场景 duration"
                "（误差≤0.15s）；所有场景时长之和必须严格等于 total_duration。"
                "每个镜头都必须给出 narration_segment，且每个场景内全部 shots 的"
                " narration_segment 按 shot.sequence 顺序直接拼接必须逐字等于该场景的 narration。"
                "visual_type 只能是 illustration/diagram/text/chart/footage/animation。"
                "camera.shot_size 只能是 远景/全景/中景/近景/特写；camera.movement 只能是 "
                "固定/推/拉/摇/移/跟；camera.angle 只能是 平视/俯视/仰视/侧视。"
                "animation.enter 只能是 none/fade/fade-up/zoom-in/slide-left；"
                "animation.loop 只能是 none/drift/pulse/sway；"
                "animation.exit 只能是 none/fade/zoom-out；"
                "animation.easing 只能是 linear/ease-out/ease-in-out/spring。"
                "subtitles 按旁白分句给时间轴，in/out 是镜头内相对秒，必须 out>in 且 out≤shot.duration，"
                "同一镜头内字幕时间轴不得重叠；style 只能是 caption/emphasis。"
                "assets 按画面需要给 requirement：type 大多为 image，"
                "generation_method 只能是 ai-image/ai-video/stock/manual/undecided/none"
                "（undecided=有需求但方式未定，none=无需素材），"
                "requirement 写清楚画面内容供未来文生图使用。",
                f"项目：{project_data}\n知识内容：{latest.content_json}",
            )
            storyboard = Storyboard.model_validate(result)
            async with SessionLocal() as db:
                await save_storyboard_version(
                    db, project_data["id"], storyboard.model_dump(by_alias=True),
                )
        elif task.task_type == "render":
            async with SessionLocal() as db:
                latest = await db.scalar(select(StoryboardVersion).where(
                    StoryboardVersion.project_id == project_data["id"]
                ).order_by(desc(StoryboardVersion.version)).limit(1))
            if not latest:
                raise ValueError("尚无分镜版本，无法渲染视频。请先生成分镜。")
            # 旧版本可能存的是 v1 扁平结构，先经 pydantic 归一化为 v2 再交给渲染器。
            storyboard = Storyboard.model_validate(latest.storyboard_json)

            async def report_render_progress(progress: int, step: str):
                await set_task(task_id, progress=progress, current_step=step)

            await RenderService().render_project(
                project_data["id"], storyboard.model_dump(by_alias=True),
                description=project_data["description"],
                on_progress=report_render_progress,
            )
        else:
            raise ValueError(f"不支持的任务类型：{task.task_type}")
        await set_task(task_id, status="completed", progress=100, current_step="已完成",
                       completed_at=utcnow(), error_message=None)
    except asyncio.CancelledError:
        await set_task(task_id, status="cancelled", current_step="已取消", completed_at=utcnow())
        raise
    except Exception as exc:
        await set_task(task_id, status="failed", progress=0, current_step="生成失败",
                       error_message=str(exc), completed_at=utcnow())
