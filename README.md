# Mavoryx

Mavoryx 是 Lumivora 的 Python 后端，当前实现 M2：项目管理、任务管理、AI 内容生成和 Storyboard 分镜管理。

## 环境要求
- Python 3.12
- uv
- Windows PowerShell

## 首次安装或依赖同步

```powershell
uv sync --extra dev
```

首次创建配置时才执行：

```powershell
Copy-Item .env.example .env
```

如果 `.env` 已存在，不要覆盖。请在 `.env` 中配置 `LLM_API_KEY`。已验证的火山方舟模型配置默认值保留在 `.env.example` 中。

## 启动

```powershell
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

接口文档：http://127.0.0.1:8000/docs

## API
- `POST/GET /api/v1/projects`
- `GET/PATCH/DELETE /api/v1/projects/{project_id}`
- `POST /api/v1/projects/{project_id}/generate-content`
- `POST /api/v1/projects/{project_id}/generate-storyboard`
- `GET /api/v1/projects/{project_id}/tasks`
- `GET /api/v1/tasks/{task_id}`
- `POST /api/v1/tasks/{task_id}/cancel`
- `POST /api/v1/tasks/{task_id}/retry`
- `GET /api/v1/projects/{project_id}/content`
- `GET/PUT /api/v1/projects/{project_id}/storyboard`

## 测试

```powershell
uv run pytest
```

## 当前实现边界
任务执行器使用进程内 asyncio task，适合单实例开发阶段；服务重启时正在执行的任务不会自动恢复。正式部署前应替换为持久化队列（如 Redis + Celery/Arq）。SQLite 为默认开发数据库，可通过 `DATABASE_URL` 切换 PostgreSQL。内容生成需要配置 LiteLLM 供应商凭据。
