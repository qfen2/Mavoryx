import json
from typing import Any
from app.core.config import settings

class LLMNotConfigured(RuntimeError):
    pass

async def complete_json(system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], str, dict]:
    if not settings.llm_api_key:
        raise LLMNotConfigured("未配置 LLM_API_KEY，请在 Mavoryx/.env 中填写模型 API Key。")
    from litellm import acompletion
    response = await acompletion(
        model=settings.llm_default_model,
        api_key=settings.llm_api_key,
        api_base=settings.llm_api_base,
        timeout=settings.llm_timeout,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    raw = response.choices[0].message.content or "{}"
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型返回的内容不是合法 JSON：{exc}") from exc
    usage_obj = getattr(response, "usage", None)
    usage = {}
    if usage_obj:
        usage = {
            "prompt_tokens": getattr(usage_obj, "prompt_tokens", 0),
            "completion_tokens": getattr(usage_obj, "completion_tokens", 0),
            "total_tokens": getattr(usage_obj, "total_tokens", 0),
        }
    return parsed, settings.llm_default_model, usage
