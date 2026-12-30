from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.api.routes import router
from app.core.config import settings
from app.db import engine, init_db
from app.migrations import ensure_storyboard_version_constraint

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    # 增量迁移：为 storyboard_versions 补 (project_id, version) 唯一约束（幂等）。
    await ensure_storyboard_version_constraint(engine)
    yield

app = FastAPI(title=settings.app_name, version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list,
                   allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
app.include_router(router, prefix=settings.api_v1_prefix)

@app.get("/")
async def root():
    return {"name": settings.app_name, "docs": "/docs", "api": settings.api_v1_prefix}
