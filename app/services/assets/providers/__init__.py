"""素材 Provider 层（M3.2）。

base 定义协议 / 数据类 / 异常；seedream 实现火山方舟 AgentPlan Seedream
图片生成 Provider。调用方（阶段 2 任务执行器）只依赖协议与异常。
"""

from __future__ import annotations

from .base import (
    ImageGenRequest,
    ImageGenResult,
    ImageProvider,
    ProviderContentBlocked,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
)
from .seedream import SeedreamProvider, generate_image

__all__ = [
    "ImageGenRequest",
    "ImageGenResult",
    "ImageProvider",
    "ProviderContentBlocked",
    "ProviderError",
    "ProviderRateLimited",
    "ProviderTimeout",
    "SeedreamProvider",
    "generate_image",
]
