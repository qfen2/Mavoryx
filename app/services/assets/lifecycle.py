"""素材生命周期状态机（M3.1）。

Asset.status 的唯一权威转移表集中在此，任何服务层代码不得绕过
validate_transition / can_transition 自行改写状态。
"""

from __future__ import annotations

ASSET_STATUSES = ("pending", "generating", "ready", "failed", "cancelled")

# 合法转移表：
# - ready -> pending 仅限「显式重生成准备」（用户发起 retry / regenerate）；
# - ready -> failed 仅限「文件缺失检测路径」（磁盘校验发现文件丢失/损坏）；
# - pending/failed/cancelled -> ready 仅限「手动上传/替换路径」（M3.3
#   manager.upload_file：用户本地图片直接落盘置 ready）；生成路径仍走
#   generating -> ready，不经这三条。
_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "pending": ("generating", "cancelled", "ready"),
    "generating": ("ready", "failed", "cancelled"),
    "failed": ("pending", "cancelled", "ready"),
    "cancelled": ("pending", "ready"),
    "ready": ("pending", "failed"),
}


class IllegalAssetTransition(ValueError):
    """非法状态转移。from_status / to_status 记录两端状态。"""

    def __init__(self, from_status: str, to_status: str) -> None:
        self.from_status = from_status
        self.to_status = to_status
        super().__init__(
            f"Illegal asset status transition: {from_status!r} -> {to_status!r}"
        )


def validate_transition(from_status: str, to_status: str) -> None:
    """校验转移是否合法，非法即抛 IllegalAssetTransition。"""
    if to_status not in _TRANSITIONS.get(from_status, ()):
        raise IllegalAssetTransition(from_status, to_status)


def can_transition(from_status: str, to_status: str) -> bool:
    """判断转移是否合法（不抛异常）。"""
    return to_status in _TRANSITIONS.get(from_status, ())


def allowed_next(status: str) -> tuple[str, ...]:
    """返回某状态可转移到的全部后续状态。"""
    return _TRANSITIONS.get(status, ())
