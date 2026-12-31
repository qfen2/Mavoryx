import asyncio
import functools

from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Response, File, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select, func, desc
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.models import Project, GenerationTask, GeneratedContent, StoryboardVersion, Asset, AssetShotLink
from app.schemas import (
    GenerateRequest,
    ProjectCreate,
    ProjectOut,
    ProjectUpdate,
    Storyboard,
    StoryboardSave,
    TaskOut,
)
from app.services.generation import VersionConflictError, run_generation, save_storyboard_version
from app.services.render_service import render_output_path
from app.services.aspect import normalize_aspect
from app.services.assets.manager import (
    AssetLockedError,
    AssetManager,
    AssetNotFoundError,
    InvalidAssetStateError,
    storage as asset_storage,
)
from app.services.assets.schemas import (
    AssetCreate,
    AssetFileCheckOut,
    AssetLinkRequest,
    AssetOut,
    AssetUpdate,
)
from app.services.assets.storage import PathSafetyError, StorageError
from app.core.config import settings

router = APIRouter()
_running: dict[str, asyncio.Task] = {}


def _spawn_generation(task_id: str) -> None:
    """启动生成任务并登记到 _running；任务结束（完成/失败/取消）时自动清理登记。"""
    handle = asyncio.create_task(run_generation(task_id))
    _running[task_id] = handle
    handle.add_done_callback(
        lambda _handle, task_id=task_id: _running.pop(task_id, None),
    )

@router.get("/health")
async def health():
    return {"status": "ok", "service": "Mavoryx"}

@router.post("/projects", response_model=ProjectOut, status_code=201)
async def create_project(payload: ProjectCreate, db: AsyncSession = Depends(get_db)):
    project = Project(**payload.model_dump())
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project

@router.get("/projects")
async def list_projects(page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100),
                        db: AsyncSession = Depends(get_db)):
    total = await db.scalar(select(func.count()).select_from(Project))
    result = await db.scalars(select(Project).order_by(desc(Project.updated_at))
                              .offset((page-1)*page_size).limit(page_size))
    return {"items": [ProjectOut.model_validate(p) for p in result.all()],
            "total": total or 0, "page": page, "page_size": page_size}

@router.get("/projects/{project_id}", response_model=ProjectOut)
async def get_project(project_id: str, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project: raise HTTPException(404, "项目不存在")
    return project

@router.patch("/projects/{project_id}", response_model=ProjectOut)
async def update_project(project_id: str, payload: ProjectUpdate, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project: raise HTTPException(404, "项目不存在")
    for key, value in payload.model_dump(exclude_unset=True).items():
        setattr(project, key, value)
    await db.commit()
    await db.refresh(project)
    return project

@router.delete("/projects/{project_id}", status_code=204)
async def delete_project(project_id: str, db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project: raise HTTPException(404, "项目不存在")
    # Delete dependents explicitly to avoid implicit async lazy-loading during ORM cascade.
    for model in (GenerationTask, GeneratedContent, StoryboardVersion):
        rows = await db.scalars(select(model).where(model.project_id == project_id))
        for row in rows.all():
            await db.delete(row)
    await db.delete(project)
    await db.commit()

async def create_task(project_id: str, task_type: str, db: AsyncSession,
                      asset_id: str | None = None, task_payload: dict | None = None):
    active = await db.scalar(select(GenerationTask).where(
        GenerationTask.project_id == project_id,
        GenerationTask.task_type == task_type,
        GenerationTask.status.in_(["pending", "processing"])
    ))
    if active: raise HTTPException(409, "该项目已有相同类型的任务正在执行")
    # M3.2 阶段 3：asset_id / task_payload 由素材生成端点传入（单张 / 批量）；
    # 其余任务类型两者均为 None，行为不变。409 防重语义不变。
    task = GenerationTask(project_id=project_id, task_type=task_type,
                          asset_id=asset_id, task_payload=task_payload)
    db.add(task)
    await db.commit()
    await db.refresh(task)
    _spawn_generation(task.id)
    return task

@router.get("/projects/{project_id}/tasks")
async def project_tasks(project_id: str, db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id): raise HTTPException(404, "项目不存在")
    rows = await db.scalars(select(GenerationTask).where(
        GenerationTask.project_id == project_id).order_by(desc(GenerationTask.created_at)))
    return [TaskOut.model_validate(t) for t in rows.all()]

@router.post("/projects/{project_id}/generate-content", response_model=TaskOut, status_code=202)
async def generate_content(project_id: str, payload: GenerateRequest | None = None,
                           db: AsyncSession = Depends(get_db)):
    project = await db.get(Project, project_id)
    if not project: raise HTTPException(404, "项目不存在")
    if payload:
        if payload.topic: project.topic = payload.topic
        if payload.target_duration: project.target_duration = payload.target_duration
        await db.commit()
    return await create_task(project_id, "content", db)

@router.post("/projects/{project_id}/generate-storyboard", response_model=TaskOut, status_code=202)
async def generate_storyboard(project_id: str, db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id): raise HTTPException(404, "项目不存在")
    return await create_task(project_id, "storyboard", db)

@router.post("/projects/{project_id}/render", response_model=TaskOut, status_code=202)
async def render_project_video(project_id: str, db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    has_storyboard = await db.scalar(select(StoryboardVersion.id).where(
        StoryboardVersion.project_id == project_id).limit(1))
    if not has_storyboard:
        raise HTTPException(400, "尚无分镜版本，请先生成分镜再渲染")
    return await create_task(project_id, "render", db)

@router.get("/projects/{project_id}/video")
async def get_project_video(project_id: str, db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    path = render_output_path(project_id)
    if not path.is_file():
        raise HTTPException(404, "尚无渲染视频，请先发起渲染")
    return FileResponse(path, media_type="video/mp4", filename=path.name)

@router.get("/tasks/{task_id}", response_model=TaskOut)
async def get_task(task_id: str, db: AsyncSession = Depends(get_db)):
    task = await db.get(GenerationTask, task_id)
    if not task: raise HTTPException(404, "任务不存在")
    return task

@router.post("/tasks/{task_id}/cancel", response_model=TaskOut)
async def cancel_task(task_id: str, db: AsyncSession = Depends(get_db)):
    task = await db.get(GenerationTask, task_id)
    if not task: raise HTTPException(404, "任务不存在")
    if task.status in ["completed", "failed", "cancelled"]:
        raise HTTPException(409, "任务已结束，无法取消")
    running = _running.get(task_id)
    if running and not running.done(): running.cancel()
    task.status = "cancelled"
    task.current_step = "已取消"
    await db.commit()
    await db.refresh(task)
    return task

@router.post("/tasks/{task_id}/retry", response_model=TaskOut, status_code=202)
async def retry_task(task_id: str, db: AsyncSession = Depends(get_db)):
    old = await db.get(GenerationTask, task_id)
    if not old: raise HTTPException(404, "任务不存在")
    if old.status not in ["failed", "cancelled"]: raise HTTPException(409, "只有失败或取消的任务可以重试")
    if old.retry_count >= settings.task_max_retries: raise HTTPException(409, "已达到最大重试次数")
    # M3.2 阶段 3 补漏：重试必须携带原任务的 asset_id / task_payload，
    # 否则素材任务重试会退化成「无素材清单」的空任务。
    new = GenerationTask(project_id=old.project_id, task_type=old.task_type,
                         retry_count=old.retry_count+1,
                         asset_id=old.asset_id, task_payload=old.task_payload)
    db.add(new)
    await db.commit()
    await db.refresh(new)
    _spawn_generation(new.id)
    return new

@router.get("/projects/{project_id}/content")
async def get_content(project_id: str, db: AsyncSession = Depends(get_db)):
    row = await db.scalar(select(GeneratedContent).where(
        GeneratedContent.project_id == project_id).order_by(desc(GeneratedContent.created_at)).limit(1))
    if not row: raise HTTPException(404, "尚无生成内容")
    return {"id": row.id, "content": row.content_json, "model": row.model,
            "token_usage": row.token_usage, "created_at": row.created_at}

@router.get("/projects/{project_id}/storyboard")
async def get_storyboard(project_id: str, db: AsyncSession = Depends(get_db)):
    row = await db.scalar(select(StoryboardVersion).where(
        StoryboardVersion.project_id == project_id).order_by(desc(StoryboardVersion.version)).limit(1))
    if not row: raise HTTPException(404, "尚无分镜")
    # 旧版本可能是 v1 扁平结构：归一化为合法 v2 形状后返回（不改动已存数据）。
    storyboard = Storyboard.model_validate(row.storyboard_json)
    # 读时归一化：历史数据 aspect_ratio 可能为 None → 填统一默认画幅。
    if storyboard.aspect_ratio is None:
        storyboard.aspect_ratio = normalize_aspect(None)
    return {"id": row.id, "version": row.version,
            "storyboard": storyboard.model_dump(by_alias=True),
            "created_at": row.created_at}

@router.put("/projects/{project_id}/storyboard")
async def save_storyboard(project_id: str, payload: StoryboardSave, db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id): raise HTTPException(404, "项目不存在")
    try:
        row = await save_storyboard_version(
            db, project_id, payload.storyboard.model_dump(by_alias=True),
        )
    except VersionConflictError:
        raise HTTPException(409, "版本冲突，请重试")
    return {"id": row.id, "version": row.version, "storyboard": row.storyboard_json}


# ---------------------------------------------------------------------------
# 素材管理端点（M3.1）：一律经 AssetManager，路由层不直改 Asset 行。
# 异常翻译约定：AssetNotFoundError->404；AssetLockedError->409（素材生成中，
# 禁止该操作）；InvalidAssetStateError->409；StorageError->500；PathSafetyError->400。
# ---------------------------------------------------------------------------

_asset_manager = AssetManager()


def _asset_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AssetNotFoundError):
        return HTTPException(404, "素材不存在")
    if isinstance(exc, AssetLockedError):
        return HTTPException(409, "素材生成中，禁止该操作")
    if isinstance(exc, InvalidAssetStateError):
        return HTTPException(409, str(exc))
    if isinstance(exc, PathSafetyError):  # 先于 StorageError 判断（其子类）
        return HTTPException(400, str(exc))
    return HTTPException(500, "素材存储错误")


def _translate_asset_errors(endpoint):
    """装饰器：把素材服务层异常统一翻译为 HTTP 错误。

    functools.wraps 设置 __wrapped__，inspect.signature 默认跟随它展开，
    FastAPI 的依赖注入按原端点签名解析，不受装饰影响。
    """
    @functools.wraps(endpoint)
    async def wrapper(*args, **kwargs):
        try:
            return await endpoint(*args, **kwargs)
        except (AssetNotFoundError, AssetLockedError, InvalidAssetStateError,
                StorageError) as exc:
            raise _asset_http_error(exc) from exc
    return wrapper


async def _get_asset_row(db: AsyncSession, asset_db_id: str) -> Asset:
    """按 DB 主键直查素材行；不存在统一 404。"""
    row = await db.get(Asset, asset_db_id)
    if not row:
        raise HTTPException(404, "素材不存在")
    return row


@router.post("/projects/{project_id}/assets", response_model=AssetOut, status_code=201)
@_translate_asset_errors
async def create_asset(project_id: str, payload: AssetCreate, db: AsyncSession = Depends(get_db)):
    row = await _asset_manager.create_asset(db, project_id, payload)
    await db.commit()
    await db.refresh(row)
    return AssetOut.model_validate(row)


@router.get("/projects/{project_id}/assets")
@_translate_asset_errors
async def list_assets(project_id: str, status: str | None = Query(None),
                      db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    rows = await _asset_manager.list_assets(db, project_id, status)
    return {"items": [AssetOut.model_validate(r) for r in rows], "total": len(rows)}


@router.get("/assets/{asset_id}", response_model=AssetOut)
async def get_asset(asset_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    return AssetOut.model_validate(row)


@router.get("/projects/{project_id}/shots/{shot_id}/assets", response_model=list[AssetOut])
@_translate_asset_errors
async def list_shot_assets(project_id: str, shot_id: str, db: AsyncSession = Depends(get_db)):
    if not await db.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    rows = await _asset_manager.list_for_shot(db, project_id, shot_id)
    return [AssetOut.model_validate(r) for r in rows]


@router.patch("/assets/{asset_id}", response_model=AssetOut)
@_translate_asset_errors
async def update_asset(asset_id: str, payload: AssetUpdate, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    row = await _asset_manager.update_asset(db, row.project_id, asset_id, payload)
    await db.commit()
    await db.refresh(row)
    return AssetOut.model_validate(row)


@router.post("/assets/{asset_id}/links", response_model=AssetOut, status_code=201)
@_translate_asset_errors
async def link_asset_shot(asset_id: str, payload: AssetLinkRequest, response: Response,
                          db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    # 幂等：重复关联不报错、不重复建 link，改回 200 + 返回现状（新建才 201）。
    existing = await db.scalar(select(AssetShotLink.id).where(
        AssetShotLink.asset_db_id == asset_id, AssetShotLink.shot_id == payload.shot_id))
    if existing is not None:
        response.status_code = 200
        return AssetOut.model_validate(row)
    row = await _asset_manager.link_shot(db, row.project_id, asset_id, payload.shot_id)
    await db.commit()
    await db.refresh(row)
    return AssetOut.model_validate(row)


@router.delete("/assets/{asset_id}/links/{shot_id}", status_code=204)
@_translate_asset_errors
async def unlink_asset_shot(asset_id: str, shot_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    await _asset_manager.unlink_shot(db, row.project_id, asset_id, shot_id)
    await db.commit()


@router.delete("/assets/{asset_id}", status_code=204)
@_translate_asset_errors
async def delete_asset(asset_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    # generating 时 AssetManager 抛 AssetLockedError -> 409（素材生成中，禁止该操作）。
    await _asset_manager.delete_asset(db, row.project_id, asset_id)
    await db.commit()


@router.post("/assets/{asset_id}/retry", response_model=AssetOut)
@_translate_asset_errors
async def retry_asset(asset_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    row = await _asset_manager.prepare_retry(db, row.project_id, asset_id)
    await db.commit()
    await db.refresh(row)
    return AssetOut.model_validate(row)


@router.get("/assets/{asset_id}/file")
@_translate_asset_errors
async def get_asset_file(asset_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    if not await _asset_manager.check_file(db, row.project_id, asset_id):
        raise HTTPException(404, "素材文件缺失")
    # file_path 存相对 assets 根的 posix 全路径（"pid/aid/original.png"），
    # 末段为文件名；素材文件一律位于素材目录下的 original.{ext}。
    filename = row.file_path.rsplit("/", 1)[-1]
    path = asset_storage.absolute_path(row.project_id, asset_id, filename)
    media_type = row.mime_type or "application/octet-stream"
    return FileResponse(path, media_type=media_type, filename=path.name)


@router.get("/assets/{asset_id}/file-check", response_model=AssetFileCheckOut)
@_translate_asset_errors
async def asset_file_check(asset_id: str, db: AsyncSession = Depends(get_db)):
    row = await _get_asset_row(db, asset_id)
    present = await _asset_manager.check_file(db, row.project_id, asset_id)
    return AssetFileCheckOut(id=asset_id, file_present=present)


# ---------------------------------------------------------------------------
# 素材生成端点（M3.2 阶段 3）：只负责任务编排（校验 + 建任务），真正的
# 生成由 run_generation 的 asset 分支执行（见 services/generation.py）。
# 409 防重复用 create_task 现有语义：同项目同 task_type 只允许一个
# pending/processing 任务（docs/M3.2-plan.md §6.2）。
# ---------------------------------------------------------------------------

@router.post("/projects/{project_id}/assets/generate", response_model=TaskOut, status_code=202)
@_translate_asset_errors
async def generate_project_assets(project_id: str, payload: dict,
                                 db: AsyncSession = Depends(get_db)):
    """批量素材生成：一次请求建一个 asset 任务，覆盖 body 里的 asset_ids。

    校验：项目存在（404）；asset_ids 非空字符串列表（400）；每个素材存在
    且属于该项目（404 带明细）。素材行状态不在入口校验——批量允许部分
    失败，非法状态由执行器逐 asset 记入失败明细（plan §6.1）。
    """
    if not await db.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    asset_ids = payload.get("asset_ids") if isinstance(payload, dict) else None
    if (not isinstance(asset_ids, list) or not asset_ids
            or not all(isinstance(aid, str) and aid for aid in asset_ids)):
        raise HTTPException(400, "asset_ids 必须为非空字符串列表")
    missing: list[str] = []
    for aid in asset_ids:
        try:
            await _asset_manager.get_asset(db, project_id, aid)
        except AssetNotFoundError:
            missing.append(aid)
    if missing:
        raise HTTPException(404, f"素材不存在或不属于该项目：{', '.join(missing)}")
    return await create_task(project_id, "asset", db,
                             task_payload={"asset_ids": asset_ids})


@router.post("/assets/{asset_id}/generate", response_model=TaskOut, status_code=202)
@_translate_asset_errors
async def generate_asset(asset_id: str, db: AsyncSession = Depends(get_db)):
    """单素材生成。状态校验：pending 直接建任务；failed 先 prepare_retry
    （failed->pending，retry_count+1）——执行器只做 pending->generating，
    failed 直接建任务会被状态机拒绝而再次失败，故 API 侧先拉回 pending；
    该状态修复与 create_task 同 session，任务提交时一并落库（409 防重
    命中时未 commit，素材行不被改动）。ready/generating/cancelled 拒绝。
    """
    row = await _get_asset_row(db, asset_id)
    if not row.project_id:
        raise HTTPException(404, "素材不属于任何项目，数据异常")
    if row.status == "generating":
        raise HTTPException(409, "素材生成中，已有任务在执行")
    if row.status == "ready":
        raise HTTPException(409, "素材已就绪，无需重新生成；如需重生成请先调用 retry 接口")
    if row.status == "cancelled":
        raise HTTPException(409, "素材已取消，请先调用 retry 接口拉回 pending 再生成")
    if row.status == "failed":
        row = await _asset_manager.prepare_retry(db, row.project_id, asset_id)
    return await create_task(row.project_id, "asset", db, asset_id=asset_id)


# ---------------------------------------------------------------------------
# 素材编辑端点（M3.3）：扫描识别 + 手动上传替换。
# ---------------------------------------------------------------------------

_MAX_UPLOAD_BYTES = 30 * 1024 * 1024  # 30 MiB

@router.post("/projects/{project_id}/assets/scan")
@_translate_asset_errors
async def scan_project_assets(project_id: str, db: AsyncSession = Depends(get_db)):
    """扫描最新分镜的 ai-image 素材规格，幂等建/补 DB Asset 行并建 Shot 关联。

    可重复调用（幂等）；只为 generation_method == "ai-image" 的规格建行，
    undecided/stock/manual/none 跳过（roadmap §5.1）。
    """
    if not await db.get(Project, project_id):
        raise HTTPException(404, "项目不存在")
    result = await _asset_manager.sync_from_storyboard(db, project_id)
    await db.commit()
    return {
        "created": result["created"],
        "updated": result["updated"],
        "items": [AssetOut.model_validate(row) for row in result["assets"]],
    }

@router.put("/assets/{asset_id}/file", response_model=AssetOut)
@_translate_asset_errors
async def upload_asset_file(asset_id: str, file: UploadFile = File(...),
                            db: AsyncSession = Depends(get_db)):
    """手动上传/替换素材文件：本地图片落盘并置 ready（manual 路径）。"""
    row = await _get_asset_row(db, asset_id)
    data = await file.read()
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "上传文件超过 30MB 上限")
    if not data:
        raise HTTPException(400, "上传文件为空")
    updated = await _asset_manager.upload_file(
        db, row.project_id, asset_id, data, file.filename or "")
    await db.commit()
    await db.refresh(updated)
    return AssetOut.model_validate(updated)
