"""M3.2 阶段 3：素材生成 API 测试（单张 / 批量 / 部分失败 / 409 防重 /
校验分支 / retry 链路 / failed 素材重生成）。

隔离手法沿用 tests/test_assets.py：导入 app 模块前覆盖 DATABASE_URL 指向
tests/test_mavoryx.db；autouse fixture 每测前后 drop_all/create_all；
storage root monkeypatch 到 tmp_path；generation._get_asset_provider 的
惰性单例替换为 FakeProvider（PIL 现生成真 PNG 字节），全程不触网。
"""

import asyncio
import io
import os
from pathlib import Path

# Must be set before importing app modules because the async engine is created at import time.
TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

import app.api.routes as routes_module
import app.services.generation as generation_module
from app.db import Base, SessionLocal, engine
from app.main import app
from app.models import GenerationTask
from app.services.assets import manager as manager_module
from app.services.assets.manager import AssetManager
from app.services.assets.providers.base import ImageGenResult, ProviderContentBlocked
from app.services.assets.storage import LocalFileStorage


def _png_bytes(color=(30, 60, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format="PNG")
    return buf.getvalue()


class FakeProvider:
    """可编程失败：prompt 命中 block_tokens 任一标记 -> ProviderContentBlocked。"""

    def __init__(self):
        self.block_tokens: set[str] = {"FAIL_BLOCK"}
        self.calls: list = []

    async def generate(self, request):
        self.calls.append(request)
        prompt = request.prompt or ""
        if any(token in prompt for token in self.block_tokens):
            raise ProviderContentBlocked("测试用审核拒绝")
        return ImageGenResult(
            image_bytes=_png_bytes(),
            content_type="image/png",
            model="fake-model",
            actual_size="4x4",
            seed=request.seed if request.seed is not None else 42,
            model_params={"provider": "fake", "size": None},
        )


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


@pytest.fixture
def gen_env(tmp_path, monkeypatch):
    """临时 storage root + FakeProvider 注入 generation 单例。"""
    store = LocalFileStorage(tmp_path / "assets")
    monkeypatch.setattr(manager_module, "storage", store)
    monkeypatch.setattr(routes_module, "asset_storage", store)
    provider = FakeProvider()
    monkeypatch.setattr(generation_module, "_asset_provider_singleton", provider)
    return {"store": store, "provider": provider}


async def _make_project(client: AsyncClient, title: str = "素材生成项目") -> str:
    resp = await client.post(
        "/api/v1/projects",
        json={"title": title, "topic": "黑洞是什么", "target_duration": 60},
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_asset(client: AsyncClient, project_id: str,
                        asset_id: str, prompt: str = "星云特写") -> str:
    resp = await client.post(
        f"/api/v1/projects/{project_id}/assets",
        json={"asset_id": asset_id, "prompt": prompt},
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _wait_task(client: AsyncClient, task_id: str, timeout: float = 5.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        body = (await client.get(f"/api/v1/tasks/{task_id}")).json()
        if body["status"] in ("completed", "failed", "cancelled"):
            return body
        assert asyncio.get_running_loop().time() < deadline, f"任务超时未结束：{body}"
        await asyncio.sleep(0.01)


class TestAssetGenerationAPI:
    """HTTP 层端到端：FakeProvider + 隔离 DB + 临时 storage。"""

    async def test_single_asset_generate_end_to_end(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            asset_db_id = await _create_asset(client, project_id, "img-1")
            resp = await client.post(f"/api/v1/assets/{asset_db_id}/generate")
            assert resp.status_code == 202
            task = resp.json()
            assert task["task_type"] == "asset"
            done = await _wait_task(client, task["id"])
            assert done["status"] == "completed"
            assert done["progress"] == 100
            detail = (await client.get(f"/api/v1/assets/{asset_db_id}")).json()
            assert detail["status"] == "ready"
            assert detail["provider"] == "seedream"
            assert detail["model"] == "fake-model"
            assert detail["seed"] == 42
            assert detail["file_path"] == f"{project_id}/{asset_db_id}/original.png"
            assert (detail["width"], detail["height"]) == (4, 4)
            # 文件真实落盘且经 /file 端点可取回、PIL 可解码
            assert gen_env["store"].file_exists(
                project_id, asset_db_id, detail["file_path"])
            served = await client.get(f"/api/v1/assets/{asset_db_id}/file")
            assert served.status_code == 200
            assert served.headers["content-type"].startswith("image/png")
            Image.open(io.BytesIO(served.content)).verify()

    async def test_batch_generate_end_to_end(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            first = await _create_asset(client, project_id, "img-2a", prompt="第一个")
            second = await _create_asset(client, project_id, "img-2b", prompt="第二个")
            resp = await client.post(
                f"/api/v1/projects/{project_id}/assets/generate",
                json={"asset_ids": [first, second]},
            )
            assert resp.status_code == 202
            done = await _wait_task(client, resp.json()["id"])
            assert done["status"] == "completed"
            for asset_db_id in (first, second):
                detail = (await client.get(f"/api/v1/assets/{asset_db_id}")).json()
                assert detail["status"] == "ready"
                assert detail["model"] == "fake-model"

    async def test_batch_partial_failure(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            good = await _create_asset(client, project_id, "img-3a", prompt="正常素材")
            bad = await _create_asset(
                client, project_id, "img-3b", prompt="FAIL_BLOCK 敏感内容")
            resp = await client.post(
                f"/api/v1/projects/{project_id}/assets/generate",
                json={"asset_ids": [good, bad]},
            )
            assert resp.status_code == 202
            done = await _wait_task(client, resp.json()["id"])
            # plan §6.1：存在失败 -> 任务 failed，current_step 注明 N/M 成功
            assert done["status"] == "failed"
            assert done["current_step"] == "1/2 成功"
            assert "1/2 成功" in done["error_message"]
            good_row = (await client.get(f"/api/v1/assets/{good}")).json()
            assert good_row["status"] == "ready"
            bad_row = (await client.get(f"/api/v1/assets/{bad}")).json()
            assert bad_row["status"] == "failed"
            assert bad_row["error_message"].startswith("内容审核拒绝")

    async def test_duplicate_submission_returns_409(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            asset_db_id = await _create_asset(client, project_id, "img-4")
            # 预插一条 pending 的 asset 任务占住防重窗口（简化竞态）
            async with SessionLocal() as db:
                db.add(GenerationTask(project_id=project_id, task_type="asset"))
                await db.commit()
            single = await client.post(f"/api/v1/assets/{asset_db_id}/generate")
            assert single.status_code == 409
            batch = await client.post(
                f"/api/v1/projects/{project_id}/assets/generate",
                json={"asset_ids": [asset_db_id]},
            )
            assert batch.status_code == 409
            # 409 命中时不应有任何素材行改动
            assert (await client.get(f"/api/v1/assets/{asset_db_id}")).json()["status"] == "pending"

    async def test_validation_branches(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 项目不存在 -> 404
            missing_project = await client.post(
                "/api/v1/projects/missing-project/assets/generate",
                json={"asset_ids": ["x"]},
            )
            assert missing_project.status_code == 404
            project_id = await _make_project(client)
            # asset_ids 空 / 非列表 / 元素非字符串 -> 400
            for payload in ({"asset_ids": []}, {"asset_ids": "img-5"}, {"asset_ids": [1]}):
                resp = await client.post(
                    f"/api/v1/projects/{project_id}/assets/generate", json=payload)
                assert resp.status_code == 400
            # 跨项目素材 -> 404 带明细
            other = await _make_project(client, title="另一个项目")
            foreign = await _create_asset(client, other, "img-5o")
            resp = await client.post(
                f"/api/v1/projects/{project_id}/assets/generate",
                json={"asset_ids": [foreign]},
            )
            assert resp.status_code == 404
            assert foreign in resp.json()["detail"]
            # 单张：素材不存在 -> 404
            assert (await client.post("/api/v1/assets/no-such-asset/generate")).status_code == 404
            # ready 素材 -> 409（重新生成走 retry 的 regenerate 语义）；
            # cancelled 素材 -> 409（需先 retry 拉回 pending）
            ready = await _create_asset(client, project_id, "img-5r")
            cancelled = await _create_asset(client, project_id, "img-5c")
            mgr = AssetManager()
            async with SessionLocal() as db:
                await mgr.mark_generating(db, project_id, ready)
                saved = gen_env["store"].save_file(project_id, ready, _png_bytes(), "png")
                await mgr.mark_ready(db, project_id, ready, saved)
                await mgr.set_status(db, project_id, cancelled, "cancelled")
                await db.commit()
            resp = await client.post(f"/api/v1/assets/{ready}/generate")
            assert resp.status_code == 409
            assert "已就绪" in resp.json()["detail"]
            resp = await client.post(f"/api/v1/assets/{cancelled}/generate")
            assert resp.status_code == 409
            assert "已取消" in resp.json()["detail"]

    async def test_retry_carries_task_payload(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            good = await _create_asset(client, project_id, "img-6a", prompt="正常素材")
            bad = await _create_asset(
                client, project_id, "img-6b", prompt="FAIL_BLOCK 敏感内容")
            batch = await client.post(
                f"/api/v1/projects/{project_id}/assets/generate",
                json={"asset_ids": [good, bad]},
            )
            failed = await _wait_task(client, batch.json()["id"])
            assert failed["status"] == "failed"
            # Provider 恢复正常；按 plan §6.1 素材级重试先拉回 pending
            # （执行器只做 pending->generating；任务级重试不代改素材状态），
            # 再走任务重试：新任务必须携带 task_payload。
            gen_env["provider"].block_tokens.clear()
            for asset_db_id in (good, bad):
                prepared = await client.post(f"/api/v1/assets/{asset_db_id}/retry")
                assert prepared.status_code == 200
            resp = await client.post(f"/api/v1/tasks/{failed['id']}/retry")
            assert resp.status_code == 202
            new_id = resp.json()["id"]
            async with SessionLocal() as db:
                new_task = await db.get(GenerationTask, new_id)
                assert new_task.task_payload == {"asset_ids": [good, bad]}
                assert new_task.retry_count == 1
            done = await _wait_task(client, new_id)
            assert done["status"] == "completed"
            for asset_db_id in (good, bad):
                assert (await client.get(
                    f"/api/v1/assets/{asset_db_id}")).json()["status"] == "ready"

    async def test_retry_carries_asset_id_single(self, gen_env):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            asset_db_id = await _create_asset(
                client, project_id, "img-7", prompt="FAIL_BLOCK 被拦截")
            single = await client.post(f"/api/v1/assets/{asset_db_id}/generate")
            failed = await _wait_task(client, single.json()["id"])
            assert failed["status"] == "failed"
            gen_env["provider"].block_tokens.clear()
            # failed 素材先经素材级 retry 拉回 pending，任务级重试才能跑通
            prepared = await client.post(f"/api/v1/assets/{asset_db_id}/retry")
            assert prepared.status_code == 200
            resp = await client.post(f"/api/v1/tasks/{failed['id']}/retry")
            assert resp.status_code == 202
            new_id = resp.json()["id"]
            async with SessionLocal() as db:
                new_task = await db.get(GenerationTask, new_id)
                assert new_task.asset_id == asset_db_id
                assert new_task.task_payload is None
            done = await _wait_task(client, new_id)
            assert done["status"] == "completed"
            assert (await client.get(
                f"/api/v1/assets/{asset_db_id}")).json()["status"] == "ready"

    async def test_failed_asset_regenerate_via_generate(self, gen_env):
        """failed 素材直接再发 generate：API 侧先 prepare_retry 拉回 pending。"""
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            project_id = await _make_project(client)
            asset_db_id = await _create_asset(
                client, project_id, "img-8", prompt="FAIL_BLOCK 被拦截")
            first = await client.post(f"/api/v1/assets/{asset_db_id}/generate")
            assert first.status_code == 202
            await _wait_task(client, first.json()["id"])
            assert (await client.get(
                f"/api/v1/assets/{asset_db_id}")).json()["status"] == "failed"
            gen_env["provider"].block_tokens.clear()
            second = await client.post(f"/api/v1/assets/{asset_db_id}/generate")
            assert second.status_code == 202
            done = await _wait_task(client, second.json()["id"])
            assert done["status"] == "completed"
            detail = (await client.get(f"/api/v1/assets/{asset_db_id}")).json()
            assert detail["status"] == "ready"
            assert detail["retry_count"] == 1  # prepare_retry 拉回 pending 时 +1
