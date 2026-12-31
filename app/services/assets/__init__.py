"""素材服务包（M3.1）。

公开导出生命周期状态机、本地存储、API 模型与 Provider 协议。
注意：manager（AssetManager）不在此导出，由调用方直接
`from app.services.assets.manager import AssetManager` 导入，避免循环依赖。
"""

from __future__ import annotations

from .lifecycle import (
    ASSET_STATUSES,
    IllegalAssetTransition,
    allowed_next,
    can_transition,
    validate_transition,
)
from .providers.base import ImageGenRequest, ImageGenResult, ImageProvider
from .schemas import (
    AssetCreate,
    AssetFileCheckOut,
    AssetLinkRequest,
    AssetOut,
    AssetUpdate,
)
from .storage import LocalFileStorage, PathSafetyError, SavedFile, StorageError

__all__ = [
    # lifecycle
    "ASSET_STATUSES",
    "IllegalAssetTransition",
    "allowed_next",
    "can_transition",
    "validate_transition",
    # storage
    "LocalFileStorage",
    "PathSafetyError",
    "SavedFile",
    "StorageError",
    # schemas
    "AssetCreate",
    "AssetFileCheckOut",
    "AssetLinkRequest",
    "AssetOut",
    "AssetUpdate",
    # providers
    "ImageGenRequest",
    "ImageGenResult",
    "ImageProvider",
]
