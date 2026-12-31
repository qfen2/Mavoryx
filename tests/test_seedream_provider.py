"""SeedreamProvider 单元测试（M3.2 阶段 1）。

覆盖范围：请求构造与鉴权头、正常生成结果解析（含 negative_prompt/seed 语义）、
异常映射（超时/连接/429/400 审核与普通拒绝/401/403/5xx/结构异常/非 JSON）、
下载校验（404/超时/非图片/Content-Length 超限）、退避重试（默认退避、
Retry-After 与封顶、耗尽、永久性错误不重试、CancelledError 传播）、
尺寸预校验与四画幅/降级。

隔离手法：httpx.MockTransport 构造注入 transport，sleep 注入记录型 no-op
（零真实等待），全程零真实网络调用；图片字节用 PIL 现场生成，尾部补零
满足 provider「响应体 >= 1KB」下限（PIL 解码不受 IEND 之后附加字节影响）。
API Key 用测试占位值，断言只验证 "Bearer " 前缀，不回显、不打印 key 本体。
"""

import asyncio
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.core.config import settings
from app.services.assets.providers.base import (
    ImageGenRequest,
    ProviderContentBlocked,
    ProviderError,
    ProviderRateLimited,
    ProviderTimeout,
)
from app.services.assets.providers.seedream import SeedreamProvider

API_KEY = "test-key-not-a-real-secret"
BASE_URL = "https://ark.test/api/plan/v3"
GEN_URL = f"{BASE_URL}/images/generations"
DL_URL = "https://cdn.test/image.png"
MODEL = "doubao-seedream-5-0-flash"


# --------------------------------------------------------------------- 构造工具


def make_png(width: int, height: int) -> bytes:
    """PIL 现场生成纯色 PNG；补零到 >=1KB 以过 provider 的响应体下限。"""
    buf = BytesIO()
    Image.new("RGB", (width, height), color=(36, 48, 72)).save(buf, format="PNG")
    data = buf.getvalue()
    if len(data) < 1024:
        data += b"\x00" * (1100 - len(data))
    return data


def gen_ok(echo_size: str = "1080x1920", usage: dict | None = None) -> httpx.Response:
    """生成接口成功响应：data[0].url + 尺寸回显 + usage。"""
    return httpx.Response(
        200,
        json={
            "data": [{"url": DL_URL, "size": echo_size, "index": None}],
            "usage": usage if usage is not None else {"output_tokens": 8100},
        },
    )


def gen_429(retry_after: str | None = None) -> httpx.Response:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return httpx.Response(429, json={"error": {"message": "rate limited"}}, headers=headers)


def gen_400(message: str) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": message}})


def dl_response(png: bytes, content_type: str = "image/png",
                headers: dict | None = None) -> httpx.Response:
    hdrs = {"Content-Type": content_type}
    if headers:
        hdrs.update(headers)
    return httpx.Response(200, content=png, headers=hdrs)


class Harness:
    """记录型 MockTransport 容器：POST（生成）与 GET（下载）各自消费应答队列。

    应答项为 httpx.Response 或异常实例；异常在 handler 内原样抛出，
    用于模拟超时/连接错误/CancelledError 等传输层故障。
    """

    def __init__(self, gen: list, dl: list | None = None):
        self.gen_answers = list(gen)
        self.dl_answers = list(dl or [])
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answers = self.dl_answers if request.method == "GET" else self.gen_answers
        answer = answers.pop(0) if answers else httpx.Response(500, text="answers exhausted")
        if isinstance(answer, BaseException):  # CancelledError 不在 Exception 之下
            raise answer
        return answer

    async def fake_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def provider(self, **overrides) -> SeedreamProvider:
        return SeedreamProvider(
            api_key=API_KEY,
            base_url=BASE_URL,
            model=MODEL,
            transport=self.transport,
            sleep=self.fake_sleep,
            **overrides,
        )

    @property
    def gen_calls(self) -> int:
        return sum(1 for r in self.requests if r.method == "POST")

    @property
    def dl_calls(self) -> int:
        return sum(1 for r in self.requests if r.method == "GET")


# ------------------------------------------------------------------ A 正常生成


class TestSeedreamNormal:
    """正常路径：请求契约、结果字段、negative_prompt 与 seed 语义。"""

    async def test_request_body_and_auth_header(self):
        png = make_png(1080, 1920)
        hx = Harness(gen=[gen_ok()], dl=[dl_response(png)])
        await hx.provider().generate(
            ImageGenRequest(prompt="星云特写", size="1080x1920", seed=42)
        )
        request = hx.requests[0]
        assert request.method == "POST"
        assert str(request.url) == GEN_URL
        body = json.loads(request.content)
        assert body["model"] == MODEL
        assert body["prompt"] == "星云特写"
        assert body["size"] == "1080x1920"
        assert body["seed"] == 42
        assert body["response_format"] == "url"
        assert body["watermark"] is False
        # 鉴权头：只验证 Bearer 前缀与非空 token，不回显/比较 key 本体
        auth = request.headers.get("Authorization", "")
        assert auth.startswith("Bearer ") and len(auth) > len("Bearer ")

    async def test_full_result_fields(self):
        png = make_png(1080, 1920)
        usage = {"output_tokens": 8100}
        hx = Harness(gen=[gen_ok(usage=usage)], dl=[dl_response(png)])
        result = await hx.provider().generate(
            ImageGenRequest(prompt="黑洞吸积盘", size="1080x1920", seed=99)
        )
        assert result.image_bytes == png
        assert result.content_type == "image/png"
        assert result.model == MODEL
        assert result.requested_size == "1080x1920"
        assert result.actual_size == "1080x1920"  # PIL 实测
        assert result.needs_crop is False
        assert result.seed == 99
        assert result.response_format == "url"
        assert result.model_params["provider"] == "seedream"
        assert result.model_params["model"] == MODEL
        assert result.model_params["size"] == "1080x1920"
        assert result.model_params["watermark"] is False
        assert result.model_params["response_size"] == "1080x1920"
        assert result.usage == usage
        assert hx.gen_calls == 1 and hx.dl_calls == 1

    async def test_negative_prompt_not_sent_but_recorded(self):
        png = make_png(1080, 1920)
        hx = Harness(gen=[gen_ok()], dl=[dl_response(png)])
        result = await hx.provider().generate(
            ImageGenRequest(prompt="清澈星空", negative_prompt="模糊", size="1080x1920")
        )
        body = json.loads(hx.requests[0].content)
        assert "negative_prompt" not in body  # 键级检查，不含 negative_prompt_unsupported
        assert result.model_params["negative_prompt_unsupported"] is True

    async def test_seed_absent_omitted_from_body(self):
        png = make_png(1080, 1920)
        hx = Harness(gen=[gen_ok()], dl=[dl_response(png)])
        await hx.provider().generate(ImageGenRequest(prompt="无种子", size="1080x1920"))
        body = json.loads(hx.requests[0].content)
        assert "seed" not in body


# ------------------------------------------------------------------ B 异常映射


class TestSeedreamErrors:
    """错误映射：全部 1 次调用即抛（max_attempts=1），transport 恰好 1 次。"""

    @pytest.fixture(autouse=True)
    def one_attempt(self, monkeypatch):
        monkeypatch.setattr(settings, "seedream_max_attempts", 1)

    async def test_read_timeout_maps_to_provider_timeout(self):
        hx = Harness(gen=[httpx.ReadTimeout("timed out")])
        with pytest.raises(ProviderTimeout) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert exc_info.value.retryable is True
        assert hx.gen_calls == 1

    async def test_connect_error_maps_to_retryable_provider_error(self):
        hx = Harness(gen=[httpx.ConnectError("refused")])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert not isinstance(exc_info.value, ProviderTimeout)
        assert exc_info.value.retryable is True
        assert hx.gen_calls == 1

    async def test_429_with_retry_after(self):
        hx = Harness(gen=[gen_429(retry_after="3")])
        with pytest.raises(ProviderRateLimited) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert exc_info.value.retry_after == 3.0
        assert hx.gen_calls == 1

    async def test_400_moderation_maps_to_content_blocked(self):
        hx = Harness(gen=[gen_400("内容审核未通过：提示词含敏感内容")])
        with pytest.raises(ProviderContentBlocked) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert exc_info.value.retryable is False
        assert exc_info.value.status_code == 400
        assert hx.gen_calls == 1

    async def test_400_plain_error_not_content_blocked(self):
        hx = Harness(gen=[gen_400("invalid size parameter")])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert not isinstance(exc_info.value, ProviderContentBlocked)
        assert exc_info.value.status_code == 400
        assert hx.gen_calls == 1

    async def test_401_maps_to_auth_error_without_key_leak(self):
        hx = Harness(gen=[httpx.Response(401, json={"error": {"message": "bad key"}})])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "认证" in str(exc_info.value)
        assert API_KEY not in str(exc_info.value)
        assert hx.gen_calls == 1

    async def test_403_maps_to_permission_error(self):
        hx = Harness(gen=[httpx.Response(403, json={"error": {"message": "forbidden"}})])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "权限" in str(exc_info.value)
        assert hx.gen_calls == 1

    async def test_500_maps_to_retryable_provider_error(self):
        hx = Harness(gen=[httpx.Response(500, text="server error")])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert exc_info.value.retryable is True
        assert exc_info.value.status_code == 500
        assert hx.gen_calls == 1

    @pytest.mark.parametrize("body", [
        {"usage": {}},  # data 缺失
        {"data": []},  # data 为空
        {"data": [{"index": None, "url": ""}]},  # data[0].url 为空
        {"data": [{"index": None}]},  # data[0] 无 url 键
    ])
    async def test_malformed_data_raises_structure_error(self, body):
        hx = Harness(gen=[httpx.Response(200, json=body)])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "响应结构异常" in str(exc_info.value)
        assert exc_info.value.retryable is False
        assert hx.gen_calls == 1

    async def test_200_non_json_body(self):
        hx = Harness(gen=[httpx.Response(200, content=b"<html>not json</html>")])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "JSON 解析失败" in str(exc_info.value)
        assert hx.gen_calls == 1

    async def test_download_404(self):
        hx = Harness(gen=[gen_ok()], dl=[httpx.Response(404, text="gone")])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "图片下载失败" in str(exc_info.value)
        assert exc_info.value.retryable is False
        assert hx.gen_calls == 1 and hx.dl_calls == 1

    async def test_download_timeout(self):
        hx = Harness(gen=[gen_ok()], dl=[httpx.ReadTimeout("dl timed out")])
        with pytest.raises(ProviderTimeout) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "图片下载超时" in str(exc_info.value)
        assert exc_info.value.retryable is True

    async def test_download_non_image_content(self):
        hx = Harness(
            gen=[gen_ok()],
            dl=[httpx.Response(200, content=b"<html>" + b"x" * 2048,
                               headers={"Content-Type": "text/html"})],
        )
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "不是有效图片" in str(exc_info.value)
        assert hx.dl_calls == 1

    async def test_download_content_length_over_limit(self):
        hx = Harness(
            gen=[gen_ok()],
            dl=[dl_response(make_png(1080, 1920),
                            headers={"Content-Length": "52428801"})],
        )
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert "大小限制" in str(exc_info.value)
        assert hx.dl_calls == 1


# ------------------------------------------------------------------ C 退避重试


class TestSeedreamRetry:
    """重试机制：默认退避 / Retry-After 优先与封顶 / 耗尽 / 永久性不重试。"""

    @pytest.fixture(autouse=True)
    def four_attempts(self, monkeypatch):
        monkeypatch.setattr(settings, "seedream_max_attempts", 4)

    async def test_429_twice_then_success_backoff_2_4(self):
        png = make_png(1080, 1920)
        hx = Harness(gen=[gen_429(), gen_429(), gen_ok()], dl=[dl_response(png)])
        result = await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert result.image_bytes == png
        assert hx.gen_calls == 3
        assert hx.sleeps == [2.0, 4.0]

    async def test_retry_after_1_overrides_default_backoff(self):
        png = make_png(1080, 1920)
        hx = Harness(gen=[gen_429(retry_after="1"), gen_ok()], dl=[dl_response(png)])
        await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx.sleeps == [1.0]

    async def test_retry_after_capped_at_30_seconds(self):
        png = make_png(1080, 1920)
        hx = Harness(gen=[gen_429(retry_after="120"), gen_ok()], dl=[dl_response(png)])
        await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx.sleeps == [30.0]

    async def test_429_exhausts_max_attempts(self):
        hx = Harness(gen=[gen_429(), gen_429(), gen_429(), gen_429()])
        with pytest.raises(ProviderRateLimited):
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx.gen_calls == 4
        assert hx.sleeps == [2.0, 4.0, 8.0]

    async def test_content_blocked_no_retry(self):
        hx = Harness(gen=[gen_400("内容审核未通过")])
        with pytest.raises(ProviderContentBlocked):
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx.gen_calls == 1
        assert hx.sleeps == []

    async def test_permanent_errors_no_retry(self):
        # 401 与普通 400 均为永久性错误：单次即抛，不退避
        hx = Harness(gen=[httpx.Response(401, json={"error": {"message": "bad key"}})])
        with pytest.raises(ProviderError):
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx.gen_calls == 1 and hx.sleeps == []
        hx2 = Harness(gen=[gen_400("invalid parameter")])
        with pytest.raises(ProviderError):
            await hx2.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx2.gen_calls == 1 and hx2.sleeps == []

    async def test_500_once_then_success(self):
        png = make_png(1080, 1920)
        hx = Harness(
            gen=[httpx.Response(500, text="server error"), gen_ok()],
            dl=[dl_response(png)],
        )
        result = await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert result.image_bytes == png
        assert hx.gen_calls == 2
        assert hx.sleeps == [2.0]

    async def test_cancelled_error_propagates_not_swallowed(self):
        # sleep 为 no-op 时取消信号不被吞掉：CancelledError 原样传播，而非 ProviderError
        hx = Harness(gen=[asyncio.CancelledError()])
        with pytest.raises(asyncio.CancelledError):
            await hx.provider().generate(ImageGenRequest(prompt="p", size="1080x1920"))
        assert hx.gen_calls == 1
        assert hx.sleeps == []


# ------------------------------------------------------------------ D 尺寸约束


class TestSeedreamSizes:
    """四画幅正常生成、实际尺寸降级、预校验拒绝、默认档位。"""

    @pytest.mark.parametrize("aspect,target", [
        ("9:16", "1080x1920"),
        ("16:9", "1920x1080"),
        ("1:1", "1080x1080"),
        ("4:3", "1440x1080"),
    ])
    async def test_four_aspect_ratios(self, aspect, target):
        width, height = (int(v) for v in target.split("x"))
        png = make_png(width, height)
        hx = Harness(gen=[gen_ok(echo_size=target)], dl=[dl_response(png)])
        result = await hx.provider().generate(
            ImageGenRequest(prompt=f"{aspect} 画幅", size=target)
        )
        body = json.loads(hx.requests[0].content)
        assert body["size"] == target
        assert result.requested_size == target
        assert result.actual_size == target
        assert result.needs_crop is False
        assert result.model_params["response_size"] == target

    async def test_actual_size_mismatch_marks_needs_crop(self):
        # 服务端返回尺寸与请求不一致（1080x1928）：记实际值并标记需裁剪
        png = make_png(1080, 1928)
        hx = Harness(gen=[gen_ok(echo_size="1080x1928")], dl=[dl_response(png)])
        result = await hx.provider().generate(
            ImageGenRequest(prompt="降级测试", size="1080x1920")
        )
        assert result.requested_size == "1080x1920"
        assert result.actual_size == "1080x1928"
        assert result.needs_crop is True

    @pytest.mark.parametrize("bad_size", [
        "512x512",      # 总像素低于下限 921600
        "20000x20000",  # 总像素超上限 4624220
        "30x1",         # 极端宽高比（同时总像素不足）
        "9600x96",      # 总像素达标但宽高比 100 超上限 16
    ])
    async def test_size_prevalidation_rejects_without_request(self, bad_size):
        hx = Harness(gen=[], dl=[])
        with pytest.raises(ProviderError) as exc_info:
            await hx.provider().generate(ImageGenRequest(prompt="p", size=bad_size))
        assert exc_info.value.retryable is False
        assert hx.requests == []  # 预校验先于任何 HTTP 调用

    async def test_default_size_2048x2048_when_size_omitted(self):
        png = make_png(2048, 2048)
        hx = Harness(gen=[gen_ok(echo_size="2048x2048")], dl=[dl_response(png)])
        result = await hx.provider().generate(ImageGenRequest(prompt="默认档"))
        body = json.loads(hx.requests[0].content)
        assert body["size"] == "2048x2048"
        assert result.requested_size == "2048x2048"
        assert result.needs_crop is False
