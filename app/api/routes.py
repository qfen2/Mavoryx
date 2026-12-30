import asyncio
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks
from fastapi.responses import FileResponse
from sqlalchemy import select, func, desc
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.models import Project, GenerationTask, GeneratedContent, StoryboardVersion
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

async def create_task(project_id: str, task_type: str, db: AsyncSession):
    active = await db.scalar(select(GenerationTask).where(
        GenerationTask.project_id == project_id,
        GenerationTask.task_type == task_type,
        GenerationTask.status.in_(["pending", "processing"])
    ))
    if active: raise HTTPException(409, "该项目已有相同类型的任务正在执行")
    task = GenerationTask(project_id=project_id, task_type=task_type)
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
    new = GenerationTask(project_id=old.project_id, task_type=old.task_type, retry_count=old.retry_count+1)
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
