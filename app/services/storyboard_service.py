import json
from app.services.llm.client import llm_service


class StoryboardService:
    async def generate(self, script: str, aspect_ratio: str, duration: int) -> dict:
        prompt = f"""
将以下科普旁白拆成可程序化渲染的分镜，严格输出 JSON，不要 Markdown 代码围栏。
画幅：{aspect_ratio}
总时长目标：{duration} 秒。
JSON 结构：
{{
  "title": "视频标题",
  "aspect_ratio": "{aspect_ratio}",
  "scenes": [
    {{
      "id": "scene-01",
      "duration_seconds": 6,
      "narration": "该场景对应的旁白",
      "visual_type": "title|text|diagram|chart|timeline|illustration",
      "visual_description": "画面内容描述",
      "elements": [
        {{"type": "text", "text": "画面文字", "emphasis": true}}
      ]
    }}
  ]
}}
要求：场景时长合计接近目标时长；每个场景表达一个重点；画面描述要具体，避免抽象空话。
旁白：
{script}
""".strip()
        raw = await llm_service.chat(
            [
                {"role": "system", "content": "你是视频分镜设计师，只输出合法 JSON。"},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            response_format={"type": "json_object"},
        )
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"模型返回的分镜不是合法 JSON：{exc}") from exc


storyboard_service = StoryboardService()
