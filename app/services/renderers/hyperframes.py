"""HyperFrames 渲染器 v0：字幕卡视频管线（Pillow 逐场景绘制 + ffmpeg 合成）。

v0 先落地无配音的字幕卡渲染：每个场景绘制一张静态 PNG 字幕卡，
按场景时长编码为 30fps H.264 视频段，再按 sequence 顺序拼接成 MP4。
"""

import asyncio
import re
import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.services.renderers.base import Renderer

# 放映室主题配色：暖炭背景 + 琥珀强调 + 纸感暖白文字
BACKGROUND_COLOR = "#171310"
ACCENT_COLOR = "#e8a33d"
TEXT_COLOR = "#eae0cd"
DIM_COLOR = "#8a7f6d"

FONT_PATH = Path("C:/Windows/Fonts/msyh.ttc")  # 微软雅黑，ttc 内含 Bold face 索引

ASPECT_RATIOS: dict[str, tuple[int, int]] = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1080, 1080),
    "4:3": (1440, 1080),
}

ProgressCallback = Callable[[int, str], Awaitable[None]]

NARRATION_CHARS_PER_LINE = 18
NARRATION_MAX_LINES = 6


def scene_progress(index: int, total: int) -> int:
    """场景循环阶段的进度映射：开始渲染第 index 个场景时为 20 + 70*index/total。"""
    return min(int(20 + 70 * index / total), 90)


def resolve_resolution(storyboard: dict, description: str | None) -> tuple[int, int]:
    """从 storyboard.aspect_ratio 或项目描述中解析分辨率，默认 16:9。"""
    ratio = storyboard.get("aspect_ratio")
    if not ratio and description:
        match = re.search(r"(9:16|16:9|1:1|4:3)", description)
        ratio = match.group(1) if match else None
    return ASPECT_RATIOS.get(str(ratio), ASPECT_RATIOS["16:9"])


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    """加载微软雅黑；ttc 内优先取 Bold face 索引，缺失时回退常规 face。"""
    try:
        if bold:
            try:
                return ImageFont.truetype(str(FONT_PATH), size, index=1)
            except OSError:
                pass  # 字体集合中没有 Bold face，回退 index 0
        return ImageFont.truetype(str(FONT_PATH), size, index=0)
    except Exception as exc:
        raise RuntimeError(
            f"无法加载中文字体 {FONT_PATH}（size={size}）：{exc}。"
            "渲染字幕卡需要系统中存在微软雅黑字体文件。"
        ) from exc


def _wrap_text(text: str, width_chars: int, max_lines: int) -> list[str]:
    """中文逐字换行：每行 ≤width_chars 字，最多 max_lines 行，超出以省略号截断。"""
    text = (text or "").replace("\n", "").strip()
    lines = [text[i : i + width_chars] for i in range(0, len(text), width_chars)]
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1][: width_chars - 1] + "…"
    return lines or [""]


def _timecode(seconds: float) -> str:
    total = max(0, round(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


class HyperFramesRenderer(Renderer):
    """字幕卡渲染管线：Pillow 绘制静态卡片，ffmpeg 编码与拼接。"""

    async def render(
        self,
        storyboard: dict,
        output_path: Path,
        *,
        description: str | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> dict:
        scenes = storyboard.get("scenes") or []
        if not scenes:
            raise ValueError("storyboard 中没有场景，无法渲染")
        scenes = sorted(scenes, key=lambda s: s.get("sequence", 0))
        width, height = resolve_resolution(storyboard, description)
        total = len(scenes)

        async def report(progress: int, step: str) -> None:
            if on_progress:
                await on_progress(progress, step)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="hyperframes-") as tmp:
            work = Path(tmp)
            segments: list[Path] = []
            cumulative = 0.0
            for index, scene in enumerate(scenes):
                duration = float(scene.get("duration") or 0)
                if duration <= 0:
                    raise ValueError(f"场景 {scene.get('scene_id', index)} 时长无效：{duration}")
                await report(scene_progress(index, total), f"渲染场景 {index + 1}/{total}")
                t_in, t_out = cumulative, cumulative + duration
                cumulative = t_out
                frame_path = work / f"scene_{index:03d}.png"
                segment_path = work / f"scene_{index:03d}.mp4"
                await asyncio.to_thread(
                    self._draw_scene_card,
                    storyboard, scene, index, total, width, height, t_in, t_out, frame_path,
                )
                await asyncio.to_thread(
                    self._encode_segment, frame_path, segment_path, duration, width, height,
                )
                segments.append(segment_path)
            await report(90, "合成视频片段")
            await asyncio.to_thread(self._concat_segments, segments, work / "concat.txt", output_path)
        return {
            "output_path": str(output_path),
            "width": width,
            "height": height,
            "scenes": total,
            "duration": cumulative,
        }

    # ---- 同步绘制 / 编码段（通过 asyncio.to_thread 调用，避免阻塞事件循环） ----

    def _draw_scene_card(
        self,
        storyboard: dict,
        scene: dict,
        index: int,
        total: int,
        width: int,
        height: int,
        t_in: float,
        t_out: float,
        frame_path: Path,
    ) -> None:
        image = Image.new("RGB", (width, height), BACKGROUND_COLOR)
        draw = ImageDraw.Draw(image)
        center_x = width / 2

        title_font = _load_font(int(width * 0.026))
        number_font = _load_font(int(width * 0.034), bold=True)
        heading_font = _load_font(int(width * 0.055), bold=True)
        body_font = _load_font(int(width * 0.036))
        tc_font = _load_font(int(width * 0.026))

        # 顶部项目标题（小）
        draw.text(
            (center_x, height * 0.06), str(storyboard.get("title") or ""),
            font=title_font, fill=DIM_COLOR, anchor="mm",
        )
        # 场景编号（mono 风格）
        draw.text(
            (center_x, height * 0.15), f"场景 {index + 1:02d}/{total:02d}",
            font=number_font, fill=ACCENT_COLOR, anchor="mm",
        )
        # 琥珀短分隔线
        line_half = width * 0.04
        draw.line(
            [(center_x - line_half, height * 0.19), (center_x + line_half, height * 0.19)],
            fill=ACCENT_COLOR, width=max(2, width // 400),
        )
        # 大标题：visual_description 前 16 字
        heading = str(scene.get("visual_description") or "").strip()[:16]
        draw.text((center_x, height * 0.27), heading, font=heading_font,
                  fill=TEXT_COLOR, anchor="mm")
        # 旁白：逐字换行，居中偏下
        lines = _wrap_text(
            str(scene.get("narration") or ""),
            NARRATION_CHARS_PER_LINE, NARRATION_MAX_LINES,
        )
        line_height = int(width * 0.036 * 1.7)
        block_top = height * 0.56 - (len(lines) - 1) * line_height / 2
        for offset, line in enumerate(lines):
            draw.text(
                (center_x, block_top + offset * line_height), line,
                font=body_font, fill=TEXT_COLOR, anchor="mm",
            )
        # 底部时间码
        draw.text(
            (center_x, height * 0.94), f"TC {_timecode(t_in)} → {_timecode(t_out)}",
            font=tc_font, fill=DIM_COLOR, anchor="mm",
        )

        frame_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(frame_path, format="PNG")

    def _encode_segment(
        self, frame_path: Path, segment_path: Path, duration: float, width: int, height: int,
    ) -> None:
        self._run_subprocess([
            "ffmpeg", "-y", "-loglevel", "error",
            "-loop", "1", "-i", str(frame_path),
            "-t", f"{duration:.3f}",
            "-vf", f"scale={width}:{height}:flags=lanczos,format=yuv420p",
            "-r", "30",
            "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
            str(segment_path),
        ])

    def _concat_segments(self, segments: list[Path], list_path: Path, output_path: Path) -> None:
        list_path.write_text(
            "\n".join(f"file '{segment.as_posix()}'" for segment in segments), encoding="utf-8",
        )
        self._run_subprocess([
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_path),
            "-c", "copy", "-movflags", "+faststart",
            str(output_path),
        ])

    def _run_subprocess(self, cmd: list[str]) -> None:
        proc = subprocess.run(
            cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            stderr = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(
                f"ffmpeg 执行失败（exit={proc.returncode}）：{stderr[-600:]}"
            )
