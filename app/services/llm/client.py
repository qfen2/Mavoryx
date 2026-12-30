import json
from typing import Any

from app.core.config import settings


class LLMNotConfigured(RuntimeError):
    """Raised when the LLM provider credentials are missing."""


async def complete_json(
    system_prompt: str,
    user_prompt: str,
) -> tuple[dict[str, Any], str, dict[str, int]]:
    """Call the configured LiteLLM model and parse a JSON object response."""
    if not settings.llm_api_key:
        raise LLMNotConfigured(
            "未配置 LLM_API_KEY，请在 Mavoryx/.env 中填写模型 API Key。"
        )

    # Lazy import keeps API startup and unit tests independent of provider SDK initialization.
    from litellm import acompletion

    response = await acompletion(
        model=settings.llm_default_model,
        api_key=settings.llm_api_key,
        api_base=settings.llm_api_base,
        timeout=settings.llm_timeout,
        response_format={"type": "json_object"},
        # LiteLLM 的 volcengine 参数白名单漏列了 response_format，但 Ark API 实际支持，
        # 通过 allowed_openai_params 显式放行以保留 JSON 模式（不能 drop_params，否则失去 JSON 约束）。
        allowed_openai_params=["response_format"],
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )

    try:
        raw = response.choices[0].message.content
    except (AttributeError, IndexError, TypeError) as exc:
        raise ValueError("模型返回结构不符合预期，未找到 choices[0].message.content。") from exc

    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("模型返回内容为空或不是文本。")

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"模型返回的内容不是合法 JSON：{exc}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("模型必须返回 JSON 对象，不能返回数组或其他 JSON 类型。")

    usage_obj = getattr(response, "usage", None)
    usage = {
        "prompt_tokens": int(getattr(usage_obj, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage_obj, "completion_tokens", 0) or 0),
        "total_tokens": int(getattr(usage_obj, "total_tokens", 0) or 0),
    }
    return parsed, settings.llm_default_model, usage
