from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field


class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    topic: str = Field(min_length=2, max_length=500)
    style: str = "清晰、有画面感的科学知识讲解"
    target_duration_seconds: int = Field(default=60, ge=15, le=600)
    aspect_ratio: Literal["16:9", "9:16", "1:1"] = "16:9"


class Project(BaseModel):
    id: str
    title: str
    topic: str
    style: str
    target_duration_seconds: int
    aspect_ratio: str
    status: str = "draft"
    created_at: datetime


class GenerateScriptRequest(BaseModel):
    topic: str
    target_duration_seconds: int = Field(default=60, ge=15, le=600)
    style: str = "面向普通观众，准确、易懂、有趣"


class ScriptResult(BaseModel):
    title: str
    narration: str
    key_points: list[str]
    estimated_duration_seconds: int
