"""渲染服务层：管理输出目录约定，并委托给 HyperFrames 渲染管线。"""

from collections.abc import Awaitable, Callable
from pathlib import Path

from app.core.config import PROJECT_ROOT
from app.services.renderers.base import Renderer
from app.services.renderers.hyperframes import HyperFramesRenderer, shot_progress  # noqa: F401

RENDER_DIR = PROJECT_ROOT / "data" / "renders"

ProgressCallback = Callable[[int, str], Awaitable[None]]


def render_output_path(project_id: str) -> Path:
    """项目成片的约定输出路径：data/renders/{project_id}.mp4。"""
    return RENDER_DIR / f"{project_id}.mp4"


class RenderService(Renderer):
    """Renderer 契约的默认实现：输出目录管理 + 委托 HyperFrames 渲染器。"""

    def __init__(self, renderer: Renderer | None = None):
        self._renderer = renderer or HyperFramesRenderer()

    async def render(
        self,
        storyboard: dict,
        output_path: Path,
        *,
        description: str | None = None,
        on_progress: ProgressCallback | None = None,
        asset_files: dict[str, str] | None = None,
    ) -> dict:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        return await self._renderer.render(
            storyboard, output_path, description=description, on_progress=on_progress,
            asset_files=asset_files,
        )

    async def render_project(
        self,
        project_id: str,
        storyboard: dict,
        *,
        description: str | None = None,
        on_progress: ProgressCallback | None = None,
        asset_files: dict[str, str] | None = None,
    ) -> dict:
        return await self.render(
            storyboard,
            render_output_path(project_id),
            description=description,
            on_progress=on_progress,
            asset_files=asset_files,
        )
