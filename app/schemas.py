from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator

class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    topic: str = Field(min_length=1, max_length=500)
    description: str | None = None
    target_duration: int = Field(default=60, ge=10, le=1800)

class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    topic: str | None = Field(default=None, min_length=1, max_length=500)
    description: str | None = None
    target_duration: int | None = Field(default=None, ge=10, le=1800)
    status: str | None = None

class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    title: str
    topic: str
    description: str | None
    target_duration: int
    status: str
    created_at: datetime
    updated_at: datetime

class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    task_type: str
    status: str
    progress: int
    current_step: str | None
    error_message: str | None
    retry_count: int
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime

class Scene(BaseModel):
    scene_id: str
    sequence: int = Field(ge=1)
    duration: float = Field(gt=0)
    narration: str
    visual_description: str
    visual_type: Literal["illustration", "diagram", "text", "chart", "footage", "animation"] = "illustration"
    camera: str | None = None
    text_overlays: list[str] = []
    assets: list[str] = []

class Storyboard(BaseModel):
    title: str
    total_duration: float = Field(gt=0)
    scenes: list[Scene] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_duration(self):
        total = sum(scene.duration for scene in self.scenes)
        if abs(total - self.total_duration) > 0.15:
            raise ValueError(f"场景时长之和 {total:.2f}s 与 total_duration {self.total_duration:.2f}s 不一致")
        sequences = [s.sequence for s in self.scenes]
        if len(sequences) != len(set(sequences)):
            raise ValueError("scene sequence 不允许重复")
        return self

class StoryboardSave(BaseModel):
    storyboard: Storyboard

class GenerateRequest(BaseModel):
    topic: str | None = None
    target_duration: int | None = Field(default=None, ge=10, le=1800)
