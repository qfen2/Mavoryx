import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api.routes import router
from app.core.config import settings
from app.db import SessionLocal, engine, init_db
from app.migrations import ensure_storyboard_version_constraint, ensure_generation_tasks_asset_id
from app.services.assets.manager import reconcile_stale_generating

logger = logging.getLogger(__name__)

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    # 增量迁移（幂等）：M2.5 版本唯一约束；M3.1 任务↔素材关联列。
    await ensure_storyboard_version_constraint(engine)
    await ensure_generation_tasks_asset_id(engine)
    # 启动对账：以磁盘文件为准恢复上次进程中断遗留的 generating 素材。
    async with SessionLocal() as db:
        fixed = await reconcile_stale_generating(db)
        if fixed:
            await db.commit()
            logger.info("启动对账：%d 个遗留 generating 素材已按磁盘状态恢复", len(fixed))
    yield

app = FastAPI(title=settings.app_name, version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list,
                   allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
app.include_router(router, prefix=settings.api_v1_prefix)

@app.get("/")
async def root():
    return {"name": settings.app_name, "docs": "/docs", "api": settings.api_v1_prefix}
