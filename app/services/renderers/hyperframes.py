"""HyperFrames 渲染器 v0：字幕卡视频管线（Pillow 逐镜头绘制 + ffmpeg 合成）。

v0 先落地无配音的字幕卡渲染：每个镜头绘制一张 PNG 字幕卡，
按镜头时长编码为 30fps H.264 视频段，再按 sequence 顺序拼接成 MP4。
camera.movement != "固定" 时通过 ffmpeg zoompan 给该段加克制的 Ken Burns 动效。
"""

import asyncio
import subprocess
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.services.aspect import aspect_to_size, normalize_aspect
from app.services.renderers.base import Renderer

# 放映室主题配色：暖炭背景 + 琥珀强调 + 纸感暖白文字
BACKGROUND_COLOR = "#171310"
ACCENT_COLOR = "#e8a33d"
TEXT_COLOR = "#eae0cd"
DIM_COLOR = "#8a7f6d"

FONT_PATH = Path("C:/Windows/Fonts/msyh.ttc")  # 微软雅黑，ttc 内含 Bold face 索引

ProgressCallback = Callable[[int, str], Awaitable[None]]

NARRATION_CHARS_PER_LINE = 18
NARRATION_MAX_LINES = 6

FPS = 30
KEN_BURNS_ZOOM = 0.08  # 动效幅度小而克制：zoom 从 1.0 到 1.08
KEN_BURNS_MOVEMENTS = ("推", "拉", "摇", "移", "跟")
TRANSITION_DURATION = 0.4  # M3.4：片段间 xfade(fade) 转场时长（秒）


def _cover_crop(image: Image.Image, width: int, height: int) -> Image.Image:
    """cover 语义：等比放大至铺满目标尺寸，再居中裁切（不拉伸变形）。"""
    src_w, src_h = image.size
    if src_w <= 0 or src_h <= 0:
        raise ValueError("图片尺寸无效")
    scale = max(width / src_w, height / src_h)
    new_w, new_h = max(1, round(src_w * scale)), max(1, round(src_h * scale))
    resized = image.resize((new_w, new_h), Image.LANCZOS)
    left = (new_w - width) // 2
    top = (new_h - height) // 2
    return resized.crop((left, top, left + width, top + height))


def shot_progress(index: int, total: int) -> int:
    """镜头循环阶段的进度映射：开始渲染第 index 个镜头时为 20 + 70*index/total。"""
    return min(int(20 + 70 * index / total), 90)


def resolve_resolution(storyboard: dict, description: str | None = None) -> tuple[int, int]:
    """渲染画幅以 storyboard.aspect_ratio 为唯一权威。

    None / 非法值经 aspect.normalize_aspect 统一兜底为默认 9:16。
    项目 description 的「视频比例」fallback 已上移到生成分镜阶段
    （generation.resolve_project_aspect 在生成时持久化进 storyboard_json），
    渲染器不再自行解析 description。
    """
    return aspect_to_size(normalize_aspect(storyboard.get("aspect_ratio")))


def _ken_burns_expressions(movement: str, frames: int) -> tuple[str, str, str]:
    """camera.movement → zoompan 的 z/x/y 表达式（on 从 0 线性推进到 frames-1）。

    推→缓慢放大；拉→缩小；摇→横移；移→纵移；跟→放大+横移。
    z/x/y 以逗号顺序返回。"""
    denom = max(frames - 1, 1)
    zoom_in = f"1+{KEN_BURNS_ZOOM}*on/{denom}"
    zoom_out = f"{1 + KEN_BURNS_ZOOM}-{KEN_BURNS_ZOOM}*on/{denom}"
    constant_zoom = f"{1 + KEN_BURNS_ZOOM}"
    center_x = "iw/2-(iw/zoom/2)"
    center_y = "ih/2-(ih/zoom/2)"
    pan_x = f"(iw-iw/zoom)*on/{denom}"
    pan_y = f"(ih-ih/zoom)*on/{denom}"
    if movement == "拉":
        return zoom_out, center_x, center_y
    if movement == "摇":  # 横移
        return constant_zoom, pan_x, center_y
    if movement == "移":  # 纵移
        return constant_zoom, center_x, pan_y
    if movement == "跟":  # 放大 + 横移
        return zoom_in, pan_x, center_y
    # 推：缓慢放大
    return zoom_in, center_x, center_y


def _main_subtitle_text(shot: dict) -> str:
    """主字幕：取该 shot 覆盖时长最大的 subtitle 的 text（并列取 in 靠前的）。

    已知限制（mp4 字幕剩余问题）：当前 mp4 是「静态字幕卡」管线——每个镜头只
    绘制一张 PNG，整段显示同一画面，因此无法按字幕各自的 in/out 时间轴逐条
    切换叠印。mp4 逐字幕时间轴渲染未实现（受静态卡限制），这里采用主字幕策略：
    只显示覆盖时长最大的一条字幕，其余字幕不叠印。
    """
    best_text = ""
    best_key: tuple[float, float] | None = None
    for subtitle in shot.get("subtitles") or []:
        if not isinstance(subtitle, dict):
            continue
        text = str(subtitle.get("text") or "").strip()
        if not text:
            continue
        try:
            start_s = float(subtitle.get("in") or 0)
            end_s = float(subtitle.get("out") or 0)
        except (TypeError, ValueError):
            start_s, end_s = 0.0, 0.0
        # 覆盖时长最大者优先；并列时 in 靠前者优先。
        key = (max(end_s - start_s, 0.0), -start_s)
        if best_key is None or key > best_key:
            best_key = key
            best_text = text
    return best_text


def _shot_subtitle_lines(shot: dict, scene: dict) -> list[str]:
    """卡面字幕文案，兜底链：主字幕（最长覆盖）→ shot.narration_segment → scene.narration。

    兜底链与前端放映厅的链路语义对齐；卡面只显示主字幕 + 镜头信息行。
    """
    text = _main_subtitle_text(shot)
    if not text:
        fallback = shot.get("narration_segment") or scene.get("narration") or ""
        text = str(fallback).strip()
    lines = _wrap_text(text, NARRATION_CHARS_PER_LINE, NARRATION_MAX_LINES)
    return lines or [""]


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
    """字幕卡渲染管线：Pillow 绘制静态卡片，ffmpeg 编码与拼接。

    M3.4：镜头若有 ready 素材文件（asset_files 传入 asset_id → 绝对路径），
    以 cover 裁切的真实图片为底图并在底部安全带叠加字幕（字幕层在素材之上）；
    无 ready 素材则回退 v0 占位字幕卡。多片段间用 ffmpeg xfade(fade) 转场。
    """

    async def render(
        self,
        storyboard: dict,
        output_path: Path,
        *,
        description: str | None = None,
        on_progress: ProgressCallback | None = None,
        asset_files: dict[str, str] | None = None,
    ) -> dict:
        scenes = storyboard.get("scenes") or []
        if not scenes:
            raise ValueError("storyboard 中没有场景，无法渲染")
        scenes = sorted(scenes, key=lambda s: s.get("sequence", 0))
        width, height = resolve_resolution(storyboard, description)

        # 展开为 (scene_index, shot_no, shots_in_scene, scene, shot) 卡片序列。
        shot_cards: list[tuple[int, int, int, dict, dict]] = []
        for scene_index, scene in enumerate(scenes):
            shots = sorted(scene.get("shots") or [], key=lambda s: s.get("sequence", 0))
            if not shots:
                raise ValueError(f"场景 {scene.get('scene_id', scene_index)} 没有镜头，无法渲染")
            for shot_no, shot in enumerate(shots, start=1):
                shot_cards.append((scene_index, shot_no, len(shots), scene, shot))
        total = len(shot_cards)

        async def report(progress: int, step: str) -> None:
            if on_progress:
                await on_progress(progress, step)

        output_path.parent.mkdir(parents=True, exist_ok=True)
        assets_used = 0
        transitions = 0
        with tempfile.TemporaryDirectory(prefix="hyperframes-") as tmp:
            work = Path(tmp)
            segments: list[Path] = []
            durations: list[float] = []
            cumulative = 0.0
            for index, (scene_index, shot_no, shots_in_scene, scene, shot) in enumerate(shot_cards):
                duration = float(shot.get("duration") or 0)
                if duration <= 0:
                    raise ValueError(f"镜头 {shot.get('shot_id', index)} 时长无效：{duration}")
                await report(shot_progress(index, total), f"渲染镜头 {index + 1}/{total}")
                t_in, t_out = cumulative, cumulative + duration
                cumulative = t_out
                frame_path = work / f"shot_{index:03d}.png"
                segment_path = work / f"shot_{index:03d}.mp4"
                camera = shot.get("camera") or {}
                movement = str(camera.get("movement") or "固定")
                # 该镜头首个 ready 素材作为底图（无则 placeholder）
                base_image = None
                for spec in shot.get("assets") or []:
                    if isinstance(spec, dict):
                        path = (asset_files or {}).get(str(spec.get("asset_id") or ""))
                        if path:
                            base_image = path
                            break
                used_image = await asyncio.to_thread(
                    self._draw_shot_card,
                    storyboard, scene, scene_index, shot, shot_no,
                    len(scenes), shots_in_scene, width, height, t_in, t_out, frame_path,
                    base_image,
                )
                if used_image:
                    assets_used += 1
                await asyncio.to_thread(
                    self._encode_segment,
                    frame_path, segment_path, duration, width, height, movement,
                )
                segments.append(segment_path)
                durations.append(duration)
            await report(90, "合成视频片段")
            if len(segments) >= 2:
                transitions = await asyncio.to_thread(
                    self._xfade_segments, segments, durations, work, output_path,
                )
            else:
                await asyncio.to_thread(
                    self._concat_segments, segments, work / "concat.txt", output_path,
                )
        return {
            "output_path": str(output_path),
            "width": width,
            "height": height,
            "scenes": len(scenes),
            "shots": total,
            "duration": cumulative,
            "assets_used": assets_used,
            "transitions": transitions,
        }

    # ---- 同步绘制 / 编码段（通过 asyncio.to_thread 调用，避免阻塞事件循环） ----

    def _draw_shot_card(
        self,
        storyboard: dict,
        scene: dict,
        scene_index: int,
        shot: dict,
        shot_no: int,
        scene_total: int,
        shots_in_scene: int,
        width: int,
        height: int,
        t_in: float,
        t_out: float,
        frame_path: Path,
        base_image: str | None = None,
    ) -> bool:
        """绘制镜头帧；返回 True 表示使用了真实素材底图卡，False 为占位字幕卡。"""
        # M3.4：有 ready 素材底图 → 真实图片卡（cover 裁切 + 底部安全带字幕）；
        # 图片读取/解码失败则静默回退占位字幕卡（渲染不因素材文件损坏而失败）。
        if base_image:
            try:
                with Image.open(base_image) as source:
                    base = _cover_crop(source.convert("RGB"), width, height)
            except Exception:  # noqa: BLE001 - 损坏/不可读素材回退占位卡
                base = None
            if base is not None:
                self._draw_image_card(
                    scene, scene_index, shot, shot_no, scene_total,
                    shots_in_scene, width, height, base, frame_path,
                )
                return True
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
        # 场景编号 + 镜头编号（mono 风格）
        draw.text(
            (center_x, height * 0.15),
            f"场景 {scene_index + 1:02d}/{scene_total:02d} · 镜头 {shot_no:02d}/{shots_in_scene:02d}",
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
        # 字幕：主字幕策略——只显示覆盖时长最大的一条（其余不叠印），兜底链
        # 主字幕 → narration_segment → 场景旁白；mp4 逐字幕时间轴渲染未实现（见
        # _main_subtitle_text 的已知限制说明）。
        lines = _shot_subtitle_lines(shot, scene)
        line_height = int(width * 0.036 * 1.7)
        block_top = height * 0.56 - (len(lines) - 1) * line_height / 2
        for offset, line in enumerate(lines):
            draw.text(
                (center_x, block_top + offset * line_height), line,
                font=body_font, fill=TEXT_COLOR, anchor="mm",
            )
        # 镜头信息行：景别·运镜·机位角度
        camera = shot.get("camera") or {}
        camera_info = "·".join(str(part) for part in (
            camera.get("shot_size") or "中景",
            camera.get("movement") or "固定",
            camera.get("angle") or "平视",
        ))
        draw.text(
            (center_x, height * 0.80), camera_info,
            font=tc_font, fill=ACCENT_COLOR, anchor="mm",
        )
        # 底部时间码（全局按 shot 序累加）
        draw.text(
            (center_x, height * 0.94), f"TC {_timecode(t_in)} → {_timecode(t_out)}",
            font=tc_font, fill=DIM_COLOR, anchor="mm",
        )

        frame_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(frame_path, format="PNG")
        return False

    def _draw_image_card(
        self, scene: dict, scene_index: int, shot: dict, shot_no: int,
        scene_total: int, shots_in_scene: int, width: int, height: int,
        base: Image.Image, frame_path: Path,
    ) -> None:
        """真实素材底图卡：全幅 cover 图 + 底部半透明安全带字幕（字幕在素材之上）。"""
        image = base.convert("RGBA")
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        odraw = ImageDraw.Draw(overlay)
        band_top = int(height * 0.62)
        odraw.rectangle([0, band_top, width, height], fill=(23, 19, 16, 205))
        image = Image.alpha_composite(image, overlay).convert("RGB")
        draw = ImageDraw.Draw(image)
        center_x = width / 2
        number_font = _load_font(int(width * 0.034), bold=True)
        body_font = _load_font(int(width * 0.036))
        draw.text(
            (center_x, band_top + height * 0.055),
            f"场景 {scene_index + 1:02d}/{scene_total:02d} · 镜头 {shot_no:02d}/{shots_in_scene:02d}",
            font=number_font, fill=ACCENT_COLOR, anchor="mm",
        )
        lines = _shot_subtitle_lines(shot, scene)
        line_height = int(width * 0.036 * 1.7)
        block_top = band_top + height * 0.135
        for offset, line in enumerate(lines):
            draw.text(
                (center_x, block_top + offset * line_height), line,
                font=body_font, fill=TEXT_COLOR, anchor="mm",
            )
        frame_path.parent.mkdir(parents=True, exist_ok=True)
        image.save(frame_path, format="PNG")

    def _encode_segment(
        self,
        frame_path: Path,
        segment_path: Path,
        duration: float,
        width: int,
        height: int,
        movement: str = "固定",
    ) -> None:
        frames = max(1, round(duration * FPS))
        if movement in KEN_BURNS_MOVEMENTS and frames >= 2:
            zoom, x_expr, y_expr = _ken_burns_expressions(movement, frames)
            # 先放大 2 倍再 zoompan，缓解整像素步进的抖动
            vf = (
                f"scale={width * 2}:{height * 2}:flags=lanczos,"
                f"zoompan=z='{zoom}':x='{x_expr}':y='{y_expr}'"
                f":d={frames}:s={width}x{height}:fps={FPS},"
                f"format=yuv420p"
            )
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(frame_path),
                "-vf", vf,
                "-r", str(FPS),
                "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
                str(segment_path),
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-loop", "1", "-i", str(frame_path),
                "-t", f"{duration:.3f}",
                "-vf", f"scale={width}:{height}:flags=lanczos,format=yuv420p",
                "-r", str(FPS),
                "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
                str(segment_path),
            ]
        self._run_subprocess(cmd)

    def _xfade_segments(
        self, segments: list[Path], durations: list[float], work: Path, output_path: Path,
    ) -> int:
        """链式 xfade(fade) 转场拼接并重编码；返回实际转场数。

        任一片段时长不足以容纳转场（≤ 转场时长 + 50ms 余量）时退回直接拼接，
        保证短视频镜头不会 ffmpeg 报错。
        """
        x = TRANSITION_DURATION
        if any(d <= x + 0.05 for d in durations):
            self._concat_segments(segments, work / "concat.txt", output_path)
            return 0
        cmd: list[str] = ["ffmpeg", "-y", "-loglevel", "error"]
        for seg in segments:
            cmd += ["-i", str(seg)]
        parts: list[str] = []
        prev = "[0:v]"
        acc = durations[0]
        for i in range(1, len(segments)):
            offset = acc - x
            out = f"[v{i:02d}]"
            parts.append(
                f"{prev}[{i}:v]xfade=transition=fade:duration={x}:offset={offset:.3f}{out}"
            )
            prev = out
            acc = acc + durations[i] - x
        cmd += [
            "-filter_complex", ";".join(parts),
            "-map", prev,
            "-c:v", "libx264", "-preset", "medium", "-pix_fmt", "yuv420p",
            "-r", str(FPS), "-movflags", "+faststart",
            str(output_path),
        ]
        self._run_subprocess(cmd)
        return len(segments) - 1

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
