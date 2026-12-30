import os
from pathlib import Path

# Must be set before importing app modules because the async engine is created at import time.
TEST_DB = Path(__file__).resolve().parent / "test_mavoryx.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB.as_posix()}"

import pytest
from httpx import ASGITransport, AsyncClient

from app.db import Base, engine
from app.main import app
from app.schemas import Storyboard


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)


@pytest.mark.asyncio
async def test_project_crud_and_pagination():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/projects",
            json={"title": "测试项目", "topic": "黑洞是什么", "target_duration": 60},
        )
        assert response.status_code == 201
        project = response.json()
        assert project["topic"] == "黑洞是什么"

        listing = await client.get("/api/v1/projects?page=1&page_size=10")
        assert listing.status_code == 200
        assert listing.json()["total"] == 1

        detail = await client.get(f"/api/v1/projects/{project['id']}")
        assert detail.status_code == 200

        update = await client.patch(
            f"/api/v1/projects/{project['id']}", json={"title": "新标题"}
        )
        assert update.status_code == 200
        assert update.json()["title"] == "新标题"

        delete = await client.delete(f"/api/v1/projects/{project['id']}")
        assert delete.status_code == 204

        missing = await client.get(f"/api/v1/projects/{project['id']}")
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_project_validation():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/v1/projects",
            json={"title": "", "topic": "黑洞", "target_duration": 2},
        )
        assert response.status_code == 422


def test_storyboard_validation():
    valid = {
        "title": "测试",
        "total_duration": 10,
        "scenes": [
            {
                "scene_id": "scene_01",
                "sequence": 1,
                "duration": 10,
                "narration": "旁白",
                "visual_description": "示意图",
                "visual_type": "diagram",
            }
        ],
    }
    assert Storyboard.model_validate(valid).total_duration == 10

    invalid_duration = {**valid, "total_duration": 12}
    with pytest.raises(ValueError):
        Storyboard.model_validate(invalid_duration)

    duplicate_sequence = {
        **valid,
        "total_duration": 20,
        "scenes": [valid["scenes"][0], {**valid["scenes"][0], "scene_id": "scene_02"}],
    }
    with pytest.raises(ValueError):
        Storyboard.model_validate(duplicate_sequence)


def test_public_imports_resolve_to_package_files():
    import app.schemas
    import app.services.llm

    assert Path(app.schemas.__file__).name == "__init__.py"
    assert Path(app.services.llm.__file__).name == "__init__.py"
    assert callable(app.services.llm.complete_json)
