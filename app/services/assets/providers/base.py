"""图片生成 Provider 协议与异常（M3.2）。

SeedreamProvider.generate(request) -> ImageGenResult，只依赖本协议。
职责边界：Provider 负责「调用远端 → 取回图片字节 + 元数据」，不落盘、
不碰 DB / AssetManager / 状态机；落盘由阶段 2 任务执行器经 storage.save_file 完成。
本文件仅含协议、数据类与异常，无任何 HTTP / SDK 调用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


class ProviderError(RuntimeError):
    """Provider 调用失败基类。

    Attributes:
        status_code: 远端返回的 HTTP 状态码（网络类错误 / 未发出请求时为 None）。
        retryable: 该错误是否属于可安全自动重试的类别（限流 / 暂态服务端 / 网络类）。
    """

    def __init__(self, message: str, *, status_code: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


class ProviderTimeout(ProviderError):
    """请求或下载超时（连接 / 读取超时）。"""

    def __init__(self, message: str = "Provider 请求超时", *, status_code: int | None = None):
        super().__init__(message, status_code=status_code, retryable=True)


class ProviderRateLimited(ProviderError):
    """远端限流（HTTP 429 / Retry-After）。"""

    def __init__(self, message: str = "Provider 限流", *, status_code: int | None = 429,
                 retry_after: float | None = None):
        super().__init__(message, status_code=status_code, retryable=True)
        self.retry_after = retry_after


class ProviderContentBlocked(ProviderError):
    """内容审核拒绝——不可自动重试，换文案或人工介入。"""

    def __init__(self, message: str = "内容审核未通过", *, status_code: int | None = None):
        super().__init__(message, status_code=status_code, retryable=False)


@dataclass
class ImageGenRequest:
    """一次图片生成请求的参数集。"""

    prompt: str
    negative_prompt: str | None = None
    size: str | None = None
    seed: int | None = None
    count: int = 1
    timeout: float | None = None


@dataclass
class ImageGenResult:
    """生成结果：图片字节 + 可追溯元数据。落盘由调用方经 storage.save_file 完成。"""

    image_bytes: bytes
    content_type: str
    model: str
    requested_size: str | None = None
    actual_size: str | None = None  # "WxH"，来自 PIL 实测
    needs_crop: bool = False
    seed: int | None = None
    response_format: str = "url"
    model_params: dict = field(default_factory=dict)  # provider/model/size/response_format/watermark
    usage: dict | None = None


class ImageProvider(Protocol):
    """图片生成后端协议：Seedream 及未来其他后端均实现此接口。"""

    async def generate(self, request: ImageGenRequest) -> ImageGenResult: ...
