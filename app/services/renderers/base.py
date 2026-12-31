from abc import ABC, abstractmethod
from pathlib import Path


class Renderer(ABC):
    @abstractmethod
    async def render(self, storyboard: dict, output_path: Path, *,
                     description: str | None = None,
                     on_progress=None,
                     asset_files: dict[str, str] | None = None) -> dict:
        """Render storyboard to an output video and return job metadata.

        asset_files（M3.4）：asset_id → 已就绪素材文件绝对路径（只读，由调用方
        解析；渲染器不触发生成，缺失时回退占位卡）。
        """
        raise NotImplementedError
