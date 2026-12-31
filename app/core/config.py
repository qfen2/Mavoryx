from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

class Settings(BaseSettings):
    app_name: str = "Mavoryx"
    api_v1_prefix: str = "/api/v1"
    database_url: str = "sqlite+aiosqlite:///./mavoryx.db"
    cors_origins: str = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    llm_default_model: str = "volcengine/deepseek-v4.1-flash-1214"
    llm_api_key: str = ""
    llm_api_base: str = "https://ark.cn-beijing.volces.com/api/plan/v3"
    llm_timeout: int = 90
    task_max_retries: int = 2

    # --- Seedream 图片生成（M3.2 阶段 1）---
    # 复用 llm_api_key（AgentPlan 同域 plan/v3），不新建 key 配置项。
    seedream_model: str = "doubao-seedream-5-0-flash"
    seedream_api_base: str = "https://ark.cn-beijing.volces.com/api/plan/v3"
    seedream_timeout: int = 120  # 生成请求超时秒
    seedream_download_timeout: int = 90  # 图片下载超时秒
    seedream_max_attempts: int = 4  # 1 次初始 + 3 次重试
    seedream_max_download_bytes: int = 52_428_800  # 下载体积上限（50 MiB）

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def seedream_endpoint(self) -> str:
        """Ark 图片生成完整端点（api_base + /images/generations）。"""
        return f"{self.seedream_api_base.rstrip('/')}/images/generations"

@lru_cache
def get_settings() -> Settings:
    return Settings()

settings = get_settings()
