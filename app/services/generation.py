import asyncio
import logging
import re
from datetime import datetime, timezone
from sqlalchemy import select, func, desc
from sqlalchemy.exc import IntegrityError
from app.db import SessionLocal
from app.models import Project, GenerationTask, GeneratedContent, StoryboardVersion, Asset
from app.schemas import Storyboard
from app.services.aspect import normalize_aspect, parse_aspect
from app.services.llm import complete_json
from app.services.render_service import RenderService

logger = logging.getLogger(__name__)


async def sync_assets_mirror(project_id: str) -> None:
    """把 Asset 行状态/文件路径镜像回写 Storyboard 的 AssetSpec（M3.3）。

    best-effort：任何失败只记日志，不影响任务终态（解耦约束 7）；
    只有发生实际变化才写新版本（防版本稀释）。AssetSpec.status 无
    cancelled 值，cancelled 映射为 pending。
    """
    try:
        async with SessionLocal() as db:
            latest = await db.scalar(select(StoryboardVersion).where(
                StoryboardVersion.project_id == project_id
            ).order_by(desc(StoryboardVersion.version)).limit(1))
            if latest is None:
                return
            storyboard = Storyboard.model_validate(latest.storyboard_json)
            rows = (await db.execute(
                select(Asset).where(Asset.project_id == project_id)
            )).scalars().all()
            by_key = {a.asset_id: a for a in rows}
            status_map = {"ready": "ready", "generating": "generating",
                          "failed": "failed", "cancelled": "pending", "pending": "pending"}
            changed = False
            for scene in storyboard.scenes:
                for shot in scene.shots:
                    for spec in shot.assets:
                        row = by_key.get(spec.asset_id)
                        if row is None:
                            continue
                        new_status = status_map.get(row.status, "pending")
                        new_ref = row.file_path if row.status == "ready" else None
                        if spec.status != new_status or spec.ref != new_ref:
                            spec.status = new_status
                            spec.ref = new_ref
                            changed = True
            if changed:
                await save_storyboard_version(
                    db, project_id, storyboard.model_dump(by_alias=True))
    except Exception:  # noqa: BLE001 - 回写失败不影响任务终态
        logger.warning("素材镜像回写失败（不影响任务）：project=%s", project_id, exc_info=True)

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


# M3.2 阶段 2：Seedream Provider 惰性单例。SeedreamProvider 构造时会校验 API Key，
# 缺 key 直接抛 ProviderError——惰性创建保证无 key 环境 import 本模块不失败，
# 仅在真正进入 asset 分支时才触发。测试可 monkeypatch generation._get_asset_provider。
_asset_provider_singleton = None


def _get_asset_provider():
    global _asset_provider_singleton
    if _asset_provider_singleton is None:
        from app.services.assets.providers.seedream import SeedreamProvider

        _asset_provider_singleton = SeedreamProvider()
    return _asset_provider_singleton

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
        # M3.2 阶段 2：素材清单须在顶部 session 关闭前取出存局部变量，
        # 分支内不再依赖已 detach 的 task 行属性。
        task_asset_id = task.asset_id
        task_payload = task.task_payload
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

            # M3.4：只读解析 ready 素材文件（永不触发 Provider/生成；无 ready 素材
            # 的镜头由渲染器回退占位卡，渲染不阻塞）。
            from app.services.assets.manager import storage as asset_storage
            asset_files: dict[str, str] = {}
            async with SessionLocal() as asset_db:
                asset_rows = (await asset_db.execute(select(Asset).where(
                    Asset.project_id == project_data["id"], Asset.status == "ready"
                ))).scalars().all()
            for a in asset_rows:
                try:
                    if a.file_path and asset_storage.file_exists(
                        project_data["id"], a.id, a.file_path
                    ):
                        fname = a.file_path.rsplit("/", 1)[-1]
                        asset_files[a.asset_id] = str(
                            asset_storage.absolute_path(project_data["id"], a.id, fname))
                except Exception:
                    continue

            async def report_render_progress(progress: int, step: str):
                await set_task(task_id, progress=progress, current_step=step)

            await RenderService().render_project(
                project_data["id"], storyboard.model_dump(by_alias=True),
                description=project_data["description"],
                on_progress=report_render_progress,
                asset_files=asset_files,
            )
        elif task.task_type == "asset":
            # M3.2 阶段 2：素材任务执行器。事务/并发语义见 docs/M3.2-plan.md §6.1——
            # 逐 asset 独立事务（每个 asset 完成即 commit），单个失败不阻断后续，
            # 允许部分成功；不触碰 storyboard 表（素材与分镜路径零耦合）。
            # 依赖一律分支内惰性 import，避免与 assets 包的循环导入。
            from app.services.assets.manager import (
                AssetManager,
                AssetNotFoundError,
                InvalidAssetStateError,
                storage,
            )
            from app.services.assets.providers.base import (
                ImageGenRequest,
                ProviderContentBlocked,
            )

            payload_ids = (task_payload or {}).get("asset_ids")
            asset_ids = (
                list(payload_ids) if payload_ids
                else ([task_asset_id] if task_asset_id else [])
            )
            project_id = project_data["id"]
            mgr = AssetManager()
            provider = _get_asset_provider()
            total = len(asset_ids)
            ok_count = 0
            fail_msgs: list[str] = []
            for idx, aid in enumerate(asset_ids):
                try:
                    async with SessionLocal() as db:
                        asset_row = await mgr.get_asset(db, project_id, aid)
                        await mgr.mark_generating(db, project_id, aid)
                        await db.commit()  # generating 先落库：进程中断可被启动对账接管
                except AssetNotFoundError:
                    fail_msgs.append(f"{aid}: 素材不存在")
                    continue
                except InvalidAssetStateError as exc:
                    fail_msgs.append(f"{aid}: {str(exc)[:200]}")
                    continue
                try:
                    prompt = asset_row.prompt
                    if not prompt:
                        raise ValueError("prompt 为空，无法生成")
                    result = await provider.generate(
                        ImageGenRequest(prompt=prompt, size=None, seed=asset_row.seed)
                    )
                    ext = {"image/png": "png", "image/jpeg": "jpg"}.get(
                        result.content_type, "img"
                    )
                    async with SessionLocal() as db:
                        saved = storage.save_file(
                            project_id, aid, result.image_bytes, ext
                        )
                        await mgr.mark_ready(
                            db, project_id, aid, saved,
                            provider="seedream",
                            model=result.model,
                            generation_params=result.model_params,
                            seed=result.seed,
                        )
                        await db.commit()
                    ok_count += 1
                    await set_task(
                        task_id,
                        progress=20 + int(70 * (idx + 1) / total),
                        current_step=f"素材 {idx + 1}/{total} 完成",
                    )
                except asyncio.CancelledError:
                    # plan §6.3 三件事：素材行 generating→cancelled、任务行
                    # cancelled、re-raise 不吞取消信号（禁 bare except 吞取消）。
                    async with SessionLocal() as db:
                        try:
                            await mgr.set_status(db, project_id, aid, "cancelled")
                            await db.commit()
                        except Exception:
                            pass  # 状态机拒绝（非 generating）时不覆盖，任务行照常置 cancelled
                    await set_task(task_id, status="cancelled", current_step="已取消",
                                   completed_at=utcnow())
                    await sync_assets_mirror(project_id)
                    raise
                except Exception as exc:
                    msg = str(exc)[:500]
                    if isinstance(exc, ProviderContentBlocked):
                        msg = f"内容审核拒绝，需人工修改需求后重试：{msg}"
                    async with SessionLocal() as db:
                        try:
                            await mgr.mark_failed(db, project_id, aid, msg)
                            await db.commit()
                        except InvalidAssetStateError:
                            await db.rollback()
                    fail_msgs.append(f"{aid}: {msg}")
            await sync_assets_mirror(project_id)
            if ok_count != total:
                # plan §6.1：存在失败 → 任务 failed，current_step 注明「N/M 成功」。
                await set_task(
                    task_id, status="failed", progress=0,
                    error_message=f"{ok_count}/{total} 成功；" + "; ".join(fail_msgs)[:800],
                    current_step=f"{ok_count}/{total} 成功",
                    completed_at=utcnow(),
                )
                return
            # 全部成功：落到 try 尾部统一 completed（progress=100，已完成）。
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
