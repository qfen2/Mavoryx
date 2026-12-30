from abc import ABC, abstractmethod
from pathlib import Path


class Renderer(ABC):
    @abstractmethod
    async def render(self, storyboard: dict, output_path: Path) -> dict:
        """Render storyboard to an output video and return job metadata."""
        raise NotImplementedError
