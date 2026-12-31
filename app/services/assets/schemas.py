"""素材 API pydantic 模型（M3.1）。

字段与 app.models.Asset 对齐；AssetOut 用于把 ORM 行透出为 JSON。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AssetCreate(BaseModel):
    asset_id: str = Field(min_length=1, max_length=120)
    shot_id: str | None = Field(default=None, min_length=1, max_length=120)
    asset_type: Literal["image", "video", "music", "sfx", "footage"] = "image"
    generation_method: Literal[
        "ai-image", "ai-video", "stock", "manual", "undecided", "none"
    ] = "none"
    prompt: str | None = None
    negative_prompt: str | None = None
    seed: int | None = None


class AssetUpdate(BaseModel):
    """部分更新：仅显式传入的字段生效（exclude_unset 语义由调用方使用）。"""

    prompt: str | None = None
    negative_prompt: str | None = None
    asset_type: Literal["image", "video", "music", "sfx", "footage"] | None = None
    generation_method: Literal[
        "ai-image", "ai-video", "stock", "manual", "undecided", "none"
    ] | None = None


class AssetLinkRequest(BaseModel):
    shot_id: str = Field(min_length=1, max_length=120)


class AssetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    project_id: str
    asset_id: str
    shot_id: str | None
    asset_type: str
    generation_method: str
    status: str
    prompt: str | None
    negative_prompt: str | None
    file_path: str | None
    mime_type: str | None
    file_size: int | None
    width: int | None
    height: int | None
    duration: float | None
    provider: str | None
    model: str | None
    generation_params: dict | None
    seed: int | None
    error_message: str | None
    retry_count: int
    created_at: datetime
    updated_at: datetime


class AssetFileCheckOut(BaseModel):
    id: str
    file_present: bool
