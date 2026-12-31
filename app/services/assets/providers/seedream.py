"""火山方舟 AgentPlan Seedream 图片生成 Provider（M3.2 阶段 1）。

阶段 0 真实调通证据（2026-12-31）：
- POST https://ark.cn-beijing.volces.com/api/plan/v3/images/generations → HTTP 200
- 请求体 {"model", "prompt", "size", "response_format": "url", "watermark": false, "seed"(可选)}
- 响应 {"data": [{"url", "size", "index": null}], "usage": {...}}
- 实测 1080x1920 出图成功，usage.output_tokens = 8100

职责边界：调用 Ark → 下载图片字节 → 返回 ImageGenResult（字节 + 元数据）。
不落盘、不碰 DB / AssetManager / 状态机——落盘与状态流转归阶段 2 任务执行器。

尺寸约束出处：byted-ark-seedream-skill references/MODELS.md ——
自定义 size 需同时满足：总像素 921600–4624220、宽高比 1/16–16
（例 2048x1024 合法，512x512 不合法）。

密钥安全：API Key 只从 settings.llm_api_key（或显式入参）读取，
一律不落日志、不进异常信息（异常可携带 status_code 属性）。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from io import BytesIO
from typing import Any

import httpx
from PIL import Image, UnidentifiedImageError

from app.core.config import settings

from .base import (
    ImageGenRequest,
    ImageGenResult,
    ProviderContentBlocked,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
)

# 官方约束（MODELS.md）：自定义 size 总像素 921600–4624220，宽高比 1/16–16。
_SIZE_RE = re.compile(r"^\d+x\d+$")
_MIN_TOTAL_PIXELS = 921_600
_MAX_TOTAL_PIXELS = 4_624_220
_MIN_ASPECT = 1 / 16
_MAX_ASPECT = 16
_DEFAULT_SIZE = "2048x2048"  # Seedream 默认档位 2K（正方形），满足官方约束

# 退避间隔（秒）：仅对 retryable 错误生效；Retry-After 优先、封顶 30s。
_BACKOFF_SECONDS = (2.0, 4.0, 8.0)
_RETRY_AFTER_CAP = 30.0
_MIN_IMAGE_BYTES = 1024  # 低于 1KB 视为异常响应体

# 400 body 命中任一关键词 → 判定为内容审核拒绝（不可重试）。
_MODERATION_KEYWORDS = ("内容审核", "敏感", "moderation", "content_policy", "sensitive")

_PIL_CONTENT_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp",
                      "bmp": "image/bmp", "gif": "image/gif", "tiff": "image/tiff"}


class SeedreamProvider:
    """火山方舟 AgentPlan Seedream 图片生成 Provider。

    职责边界：调用 Ark → 下载图片字节 → 返回 ImageGenResult（字节+元数据）。
    不落盘、不碰 DB/AssetManager/状态机——落盘与状态流转归阶段 2 任务执行器。

    入参均可注入以便测试：transport（httpx.MockTransport）、sleep（no-op async）。
    api_key 缺失时直接抛 ProviderError("未配置 API Key")——不发起任何请求。
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ):
        key = api_key if api_key is not None else settings.llm_api_key
        if not key:
            raise ProviderError("未配置 API Key：请设置 llm_api_key（AgentPlan Seedream 同域复用）")
        self._api_key = key
        base = (base_url or settings.seedream_api_base).rstrip("/")
        self._endpoint = f"{base}/images/generations"
        self._model = model or settings.seedream_model
        self._transport = transport
        self._sleep = sleep or asyncio.sleep
        self._gen_timeout = httpx.Timeout(settings.seedream_timeout, connect=10.0)
        self._dl_timeout = httpx.Timeout(settings.seedream_download_timeout, connect=10.0)
        self._max_attempts = max(1, settings.seedream_max_attempts)
        self._max_download_bytes = settings.seedream_max_download_bytes

    # ------------------------------------------------------------------ 公共入口

    async def generate(self, request: ImageGenRequest) -> ImageGenResult:
        """文生图：本地预校验 → POST（退避重试）→ 解析 URL → 下载字节 → PIL 校验。"""
        size = request.size or _DEFAULT_SIZE
        self._validate_size(size)
        if request.count and request.count > 1:
            # MODELS.md：Seedream Flash/Pro 暂不支持组图（sequential_image_generation）。
            raise ProviderError(f"不支持的请求参数：count={request.count}（Seedream 暂不支持批量生成）")

        model_params: dict[str, Any] = {
            "provider": "seedream",
            "model": self._model,
            "size": size,
            "response_format": "url",
            "watermark": False,
        }
        if request.seed is not None:
            model_params["seed"] = request.seed
        if request.negative_prompt:
            # Seedream 不支持 negative_prompt：不发送，但诚实记录，不静默丢弃。
            model_params["negative_prompt_unsupported"] = True

        payload: dict[str, Any] = dict(model_params)
        payload["prompt"] = request.prompt
        body = await self._post_with_retry(payload)
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise ProviderError("响应结构异常：data 缺失或为空")
        url = data[0].get("url")
        if not isinstance(url, str) or not url:
            raise ProviderError("响应结构异常：data[0].url 为空")
        echo_size = data[0].get("size")
        if isinstance(echo_size, str) and echo_size:
            model_params["response_size"] = echo_size

        image_bytes, content_type, actual_size = await self._download(url)
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
        return ImageGenResult(
            image_bytes=image_bytes,
            content_type=content_type,
            model=self._model,
            requested_size=size,
            actual_size=actual_size,
            needs_crop=(actual_size != size),
            seed=request.seed,
            response_format="url",
            model_params=model_params,
            usage=usage,
        )

    # ------------------------------------------------------------------ 本地预校验

    @staticmethod
    def _validate_size(size: str) -> None:
        """WxH 格式 + 官方总像素/宽高比约束，不满足 → ProviderError（不可重试）。"""
        if not _SIZE_RE.match(size):
            raise ProviderError(f"不支持的请求参数：size 须为 WxH 格式（收到 {size!r}）")
        width, height = (int(part) for part in size.split("x"))
        total = width * height
        if not _MIN_TOTAL_PIXELS <= total <= _MAX_TOTAL_PIXELS:
            raise ProviderError(
                f"不支持的请求参数：size {size} 总像素 {total} 超出 921600–4624220"
            )
        aspect = width / height
        if not _MIN_ASPECT <= aspect <= _MAX_ASPECT:
            raise ProviderError(
                f"不支持的请求参数：size {size} 宽高比 {aspect:.4f} 超出 1/16–16"
            )

    # ------------------------------------------------------------------ 退避重试

    async def _post_with_retry(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST 生成接口；仅 retryable（429/暂态 5xx/连接类网络异常/超时）退避重试。

        asyncio.CancelledError 不在本层捕获，直接向上传播；退避中的 sleep
        await 同样自然传播取消信号。
        """
        last_exc: ProviderError | None = None
        for attempt in range(self._max_attempts):
            try:
                return await self._post_once(payload)
            except ProviderError as exc:
                if not exc.retryable:
                    raise
                last_exc = exc
                if attempt == self._max_attempts - 1:
                    raise
                backoff = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)]
                retry_after = getattr(exc, "retry_after", None)
                if retry_after is not None:
                    backoff = min(retry_after, _RETRY_AFTER_CAP)
                await self._sleep(backoff)
        raise last_exc  # pragma: no cover - 循环内必 raise 或 return

    # ------------------------------------------------------------------ 单次请求

    async def _post_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        """单次 POST。生成接口不接受重定向（follow_redirects=False）。"""
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=self._gen_timeout, follow_redirects=False
            ) as client:
                resp = await client.post(self._endpoint, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"生成请求超时（{type(exc).__name__}）") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"网络错误（{type(exc).__name__}）", retryable=True) from exc

        if resp.status_code == 429:
            retry_after = self._parse_retry_after(resp.headers.get("retry-after"))
            raise ProviderRateLimited("图片生成被限流（HTTP 429）", retry_after=retry_after)
        if resp.status_code in (401, 403):
            hint = (
                "认证失败（HTTP 401）：检查 llm_api_key 权限"
                if resp.status_code == 401
                else "认证失败（HTTP 403）：API Key 权限不足"
            )
            raise ProviderError(hint, status_code=resp.status_code)
        if resp.status_code == 400:
            detail = self._error_message(resp)
            lowered = detail.lower()
            if any(keyword in lowered for keyword in _MODERATION_KEYWORDS):
                raise ProviderContentBlocked(f"内容审核未通过（HTTP 400）：{detail}", status_code=400)
            raise ProviderError(f"不支持的请求参数或请求被拒绝（HTTP 400）：{detail}", status_code=400)
        if resp.status_code >= 500:
            raise ProviderError(
                f"暂时性服务端错误（HTTP {resp.status_code}）",
                status_code=resp.status_code,
                retryable=True,
            )
        if resp.status_code != 200:
            raise ProviderError(
                f"图片生成失败（HTTP {resp.status_code}）：{self._error_message(resp)}",
                status_code=resp.status_code,
            )
        try:
            body = resp.json()
        except ValueError as exc:  # json.JSONDecodeError / UnicodeDecodeError 的父类
            raise ProviderError("响应 JSON 解析失败") from exc
        if not isinstance(body, dict):
            raise ProviderError("响应结构异常：顶层不是 JSON 对象")
        return body

    # ------------------------------------------------------------------ 工具方法

    @staticmethod
    def _error_message(resp: httpx.Response) -> str:
        """提取 error.message；提取失败返回空串（不抛异常、不含敏感信息）。"""
        try:
            body = resp.json()
        except ValueError:  # json.JSONDecodeError 的父类
            return ""
        if not isinstance(body, dict):
            return ""
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            return str(msg) if msg else ""
        msg = body.get("message")
        return str(msg) if msg else ""

    @staticmethod
    def _parse_retry_after(value: str | None) -> float | None:
        """解析 Retry-After：秒数或 HTTP 日期（均可）；无法解析返回 None。"""
        if not value:
            return None
        value = value.strip()
        try:
            return float(value)
        except ValueError:
            pass
        try:
            target = parsedate_to_datetime(value)
            return max((target - datetime.now(UTC)).total_seconds(), 0.0)
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------------ 下载图片

    async def _download(self, url: str) -> tuple[bytes, str, str]:
        """GET 图片 URL（Ark URL 会 302 至 OSS，follow_redirects=True）。

        返回 (image_bytes, content_type, actual_size "WxH")；actual_size 经 PIL 实测。
        """
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=self._dl_timeout, follow_redirects=True
            ) as client:
                resp = await client.get(url)
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"图片下载超时（{type(exc).__name__}）") from exc
        except httpx.TransportError as exc:
            raise ProviderError(f"图片下载网络错误（{type(exc).__name__}）", retryable=True) from exc

        if resp.status_code != 200:
            if resp.status_code == 429:
                raise ProviderRateLimited("图片下载被限流（HTTP 429）")
            raise ProviderError(
                f"图片下载失败（HTTP {resp.status_code}）",
                status_code=resp.status_code,
                retryable=resp.status_code >= 500,
            )
        content_length = resp.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > self._max_download_bytes:
            raise ProviderError(f"图片超过大小限制（Content-Length {content_length} > 50MiB）")
        image_bytes = resp.content
        if not image_bytes or len(image_bytes) < _MIN_IMAGE_BYTES:
            raise ProviderError("下载内容不是有效图片：响应体为空或不足 1KB")
        if len(image_bytes) > self._max_download_bytes:
            raise ProviderError("图片超过大小限制（实际字节数 > 50MiB）")

        try:
            with Image.open(BytesIO(image_bytes)) as im:
                im.verify()
                pil_format = im.format.lower() if im.format else ""
            with Image.open(BytesIO(image_bytes)) as im:
                width, height = im.size
        except (UnidentifiedImageError, Exception):  # noqa: BLE001 —— 防御性兜底：网络字节为不可信输入
            raise ProviderError("下载内容不是有效图片：PIL 校验失败") from None

        header_type = resp.headers.get("content-type", "")
        if header_type.startswith("image/"):
            content_type = header_type.split(";")[0].strip()
        else:
            content_type = _PIL_CONTENT_TYPES.get(pil_format, "")
            if not content_type:
                raise ProviderError("下载内容不是有效图片：无法识别的图片格式")
        return image_bytes, content_type, f"{width}x{height}"


# --------------------------------------------------------------------- 模块级便捷入口

_default_provider: SeedreamProvider | None = None


async def generate_image(request: ImageGenRequest) -> ImageGenResult:
    """便捷函数：用默认 Provider 单例（settings 配置）生成一张图。

    供阶段 2 任务执行器轻量调用；单例惰性创建，避免无 key 环境下 import 即失败。
    """
    global _default_provider
    if _default_provider is None:
        _default_provider = SeedreamProvider()
    return await _default_provider.generate(request)
