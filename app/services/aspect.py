"""画幅单一权威模块：归一化写法 + 画幅→分辨率映射。

M3 Seedream 的 size 参数直接复用 aspect_to_size 的返回值。
默认画幅统一兜底为 "9:16"（竖屏），所有消费方不得各自另设默认。
"""

ASPECT_VALUES = ("9:16", "16:9", "1:1", "4:3")
DEFAULT_ASPECT = "9:16"

_ASPECT_SIZES: dict[str, tuple[int, int]] = {
    "9:16": (1080, 1920),
    "16:9": (1920, 1080),
    "1:1": (1080, 1080),
    "4:3": (1440, 1080),
}


def parse_aspect(value: str | None) -> str | None:
    """解析画幅的等价写法（冒号/斜杠/x、空格、全角冒号均接受），返回规范值。

    无法解析（含 None、空串、非法值如 "21:9"）时返回 None。
    """
    if value is None:
        return None
    text = str(value).strip().replace("：", ":").replace("／", "/").replace(" ", "")
    text = text.replace("/", ":").lower().replace("x", ":")
    for candidate in ASPECT_VALUES:
        if text == candidate:
            return candidate
    return None


def normalize_aspect(value: str | None) -> str:
    """归一化为规范画幅；None/非法值统一兜底为默认 "9:16"。"""
    return parse_aspect(value) or DEFAULT_ASPECT


def aspect_to_size(aspect: str) -> tuple[int, int]:
    """画幅 → (width, height)。非法输入经 normalize_aspect 兜底为默认画幅。"""
    return _ASPECT_SIZES[normalize_aspect(aspect)]
