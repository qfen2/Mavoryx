
import asyncio

from app.core.config import settings
from litellm import acompletion


async def main():
    print("正在测试大模型连接...")
    print(f"模型：{settings.llm_default_model}")
    print(f"API Base：{settings.llm_api_base}")

    try:
        response = await acompletion(
            model=settings.llm_default_model,
            api_key=settings.llm_api_key,
            api_base=settings.llm_api_base,
            timeout=settings.llm_timeout,
            messages=[
                {
                    "role": "user",
                    "content": "请只回复：模型连接成功"
                }
            ],
        )

        content = response.choices[0].message.content

        print("\n连接成功！")
        print("模型回复：", content)
        print("Token 使用情况：", response.usage)

    except Exception as e:
        print("\n连接失败！")
        print("错误类型：", type(e).__name__)
        print("错误信息：", str(e))


if __name__ == "__main__":
    asyncio.run(main())
