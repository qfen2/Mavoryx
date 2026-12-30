from pathlib import Path
from app.services.renderers.base import Renderer


class HyperFramesRenderer(Renderer):
    """HyperFrames adapter placeholder.

    Keep the renderer contract stable while the installed HyperFrames CLI/engine
    version is verified. The adapter will own project generation, invocation,
    logs, timeout and output validation.
    """

    async def render(self, storyboard: dict, output_path: Path) -> dict:
        raise NotImplementedError(
            "HyperFrames 渲染器尚未接入。下一步先按已安装的 HyperFrames 版本实现 CLI/Producer 适配。"
        )
