from app.services.llm.client import llm_service


class ScriptService:
    async def generate(self, topic: str, duration: int, style: str) -> str:
        seconds = duration
        prompt = f"""
请为知识科普视频写一份中文旁白文案。
主题：{topic}
目标时长：约 {seconds} 秒
风格：{style}

要求：
1. 面向普通观众，先解释核心问题，再逐步展开。
2. 避免夸张、虚构数据和没有来源的确定性结论。
3. 语言自然，适合口播，不要写成论文或营销文案。
4. 按开场、主体、结尾组织，但只输出文案正文，不要输出分析过程。
""".strip()
        return await llm_service.chat(
            [
                {"role": "system", "content": "你是一名严谨、擅长通俗表达的科学科普编剧。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.65,
        )


script_service = ScriptService()
