"""本地素材文件存储（M3.1）。

StorageBackend 抽象为 M4 对象存储预留：LocalFileStorage 是当前实现。
接口形状（save_file / file_exists / delete_dir，构造参数 root 为数据根下
的相对目录，DB 持久化 relative_path 相对路径）即未来对象存储实现需满足
的契约——届时只需提供同名方法与 SavedFile 返回结构，调用方无需改动。

安全约束：
- 所有目录级入参（project_id / asset_db_id / ext）必须匹配 _SAFE_ID_RE；
- 路径操作前一律 resolve 并校验仍位于 root 内，防目录穿越；
- delete_dir 额外拒绝 root 本身及其父级、以及任何含 "renders" 的路径。
"""

from __future__ import annotations

import mimetypes
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


class StorageError(RuntimeError):
    """素材存储层错误基类。"""


class PathSafetyError(StorageError):
    """路径安全校验失败（非法 ID / 目录穿越 / 禁删目标）。"""


@dataclass
class SavedFile:
    """save_file 的返回值：DB 需要的全部文件元数据。"""

    relative_path: str  # posix 风格，相对 assets 根，如 "p1/abc/original.png"
    absolute_path: Path
    size: int
    mime_type: str
    width: int | None = None
    height: int | None = None


def _validate_id(name: str) -> None:
    """校验目录/扩展名段，防注入与穿越（../、空白、绝对路径等）。"""
    if not _SAFE_ID_RE.match(name):
        raise PathSafetyError(f"unsafe storage id segment: {name!r}")


class LocalFileStorage:
    """本地磁盘实现：root 默认为数据根下的 assets/ 目录。"""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else Path("data") / "assets"

    def dir_for(self, project_id: str, asset_db_id: str) -> Path:
        """素材目录（相对路径段），两级均过安全校验。"""
        _validate_id(project_id)
        _validate_id(asset_db_id)
        return self.root / project_id / asset_db_id

    def save_file(
        self, project_id: str, asset_db_id: str, data: bytes, ext: str
    ) -> SavedFile:
        """写入素材文件：先写 .tmp 再 os.replace 原子替换。

        ext 允许带或不带前导点，写入前剥点并过 _validate_id。
        图片且 Pillow 可用时读取宽高，否则 width/height 为 None。
        """
        ext = ext.lstrip(".")
        _validate_id(ext)
        target_dir = self.dir_for(project_id, asset_db_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        final_path = target_dir / f"original.{ext}"
        tmp_path = target_dir / f"original.{ext}.tmp"
        tmp_path.write_bytes(data)
        os.replace(tmp_path, final_path)

        mime_type = mimetypes.types_map.get(f".{ext}", "application/octet-stream")
        width: int | None = None
        height: int | None = None
        if f".{ext}" in _IMAGE_EXTS:
            try:
                from PIL import Image  # Pillow 为项目依赖，函数内 import 便于降级

                with Image.open(final_path) as img:
                    width, height = img.size
            except Exception:  # noqa: BLE001 - 读取失败不阻断保存
                width = height = None

        relative_path = f"{project_id}/{asset_db_id}/original.{ext}"
        return SavedFile(
            relative_path=relative_path,
            absolute_path=final_path,
            size=len(data),
            mime_type=mime_type,
            width=width,
            height=height,
        )

    def file_exists(self, project_id: str, asset_db_id: str, relative_path: str) -> bool:
        """校验文件存在：relative_path 为相对 assets 根的 canonical posix 路径
        （即 SavedFile.relative_path 形态，如 "pid/aid/original.png"）。

        resolve 后必须仍在 root 内，且必须落在该素材自己的目录下
        （防跨素材/跨项目读取），且是普通文件。
        """
        root_resolved = self.root.resolve()
        candidate = (self.root / relative_path).resolve()
        if not candidate.is_relative_to(root_resolved):
            return False
        expected_dir = self.dir_for(project_id, asset_db_id).resolve()
        if candidate.parent != expected_dir:
            return False
        return candidate.is_file()

    def absolute_path(self, project_id: str, asset_db_id: str, filename: str) -> Path:
        """素材文件绝对路径：三级段均过安全校验，resolve 后必须仍在 root 内。

        filename 为相对素材目录的文件名（如 "original.png"）；DB 的
        file_path 存相对 assets 根的 posix 全路径，末段即文件名。
        """
        _validate_id(project_id)
        _validate_id(asset_db_id)
        _validate_id(filename)
        root_resolved = self.root.resolve()
        target = (self.root / project_id / asset_db_id / filename).resolve()
        if not target.is_relative_to(root_resolved):
            raise PathSafetyError(f"path escapes storage root: {target}")
        return target

    def delete_dir(self, project_id: str, asset_db_id: str) -> None:
        """删除素材目录：resolve 后多重校验，防误删。"""
        root_resolved = self.root.resolve()
        target = self.dir_for(project_id, asset_db_id).resolve()
        if not target.is_relative_to(root_resolved):
            raise PathSafetyError(f"delete target escapes storage root: {target}")
        if target == root_resolved or target in root_resolved.parents:
            # 拒绝删除 root 本身或 root 的任何父级（此时 target 必为 root 祖先，
            # 但保留显式判断以防未来调用方式变化）。
            raise PathSafetyError(f"refusing to delete root or its ancestors: {target}")
        if "renders" in target.parts:
            raise PathSafetyError(f"refusing to delete renders path: {target}")
        # 幂等：素材从未落盘（如 pending 即被删）时目录不存在，视为已删除。
        if target.exists():
            shutil.rmtree(target)
