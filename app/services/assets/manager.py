"""素材管理唯一入口（M3.1）。

AssetManager 是素材管理唯一入口；状态转换一律经 lifecycle.validate_transition，
文件一律经 LocalFileStorage；路由层不得绕过本模块直改 Asset 行。
异常按类型映射 HTTP 状态码：AssetNotFoundError -> 404，AssetLockedError -> 409，
InvalidAssetStateError -> 422。
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Asset, AssetShotLink, Project
from app.services.assets import lifecycle
from app.services.assets.lifecycle import ASSET_STATUSES
from app.services.assets.schemas import AssetCreate, AssetUpdate
from app.services.assets.storage import LocalFileStorage, PathSafetyError, SavedFile, StorageError, _validate_id

# 模块级单例：root 默认 Path("data")/"assets" 为相对路径，运行时以服务进程
# CWD 为准（与 render_service 的 data/renders 约定一致），不改其默认值。
storage = LocalFileStorage()

_PROTECTED = ("generating", "ready")  # 保护态：create_asset 不动其元数据


class AssetNotFoundError(LookupError):
    """资产（或所属项目/关联）不存在。asset_db_id 携带涉事资产 DB 主键。"""

    def __init__(self, asset_db_id: str, message: str | None = None) -> None:
        self.asset_db_id = asset_db_id
        super().__init__(message or f"asset not found: {asset_db_id!r}")


class AssetLockedError(RuntimeError):
    """status == generating：拒绝删除/更新等冲突操作。"""

    def __init__(self, asset_db_id: str) -> None:
        self.asset_db_id = asset_db_id
        super().__init__(f"asset is generating, operation rejected: {asset_db_id!r}")


class InvalidAssetStateError(ValueError):
    """非法状态操作：包装 IllegalAssetTransition，或非法状态值。"""

    def __init__(self, exc_or_msg: lifecycle.IllegalAssetTransition | str) -> None:
        if isinstance(exc_or_msg, lifecycle.IllegalAssetTransition):
            self.from_status = exc_or_msg.from_status
            self.to_status = exc_or_msg.to_status
        super().__init__(str(exc_or_msg))


class AssetManager:
    """素材管理唯一入口。全部方法第一参数为 db（AsyncSession）。

    事务边界约定（M3.2 阶段 0 成文）：本类所有方法均不 commit，提交归调用方——
    API 路径由路由层在响应前 commit，任务路径由 run_generation 的独立 Session
    自行 commit（与 save_storyboard_version 现状一致）。
    """

    async def create_asset(self, db: AsyncSession, project_id: str, data: AssetCreate) -> Asset:
        """幂等 upsert（按 project_id + asset_id）：不存在 -> 新建（status 固定
        pending）；存在且 generating/ready -> 不动元数据直接返回；存在且
        pending/failed/cancelled -> 更新已显式提供的元数据。"""
        project = await db.get(Project, project_id)
        if project is None:
            raise AssetNotFoundError(data.asset_id, message=f"project not found: {project_id!r}")
        row = (
            await db.execute(
                select(Asset).where(Asset.project_id == project_id, Asset.asset_id == data.asset_id)
            )
        ).scalar_one_or_none()
        if row is None:
            row = Asset(project_id=project_id, asset_id=data.asset_id, status="pending")
            db.add(row)
            await db.flush()
            editable = True
        else:
            editable = row.status not in _PROTECTED
        if editable:
            for field in ("prompt", "negative_prompt", "asset_type", "generation_method", "seed"):
                if field in data.model_fields_set:
                    setattr(row, field, getattr(data, field))
            if data.shot_id is not None:
                row.shot_id = data.shot_id
            await db.flush()
        if data.shot_id is not None:
            await self._link(db, row, data.shot_id)
        return row

    async def get_asset(self, db: AsyncSession, project_id: str, asset_db_id: str) -> Asset:
        """跨项目读防护：查不到或 project_id 不匹配一律 AssetNotFoundError。"""
        row = await db.get(Asset, asset_db_id)
        if row is None or row.project_id != project_id:
            raise AssetNotFoundError(asset_db_id)
        return row

    async def list_assets(
        self, db: AsyncSession, project_id: str, status: str | None = None
    ) -> list[Asset]:
        if status is not None and status not in ASSET_STATUSES:
            raise InvalidAssetStateError(f"unknown asset status: {status!r}")
        stmt = select(Asset).where(Asset.project_id == project_id).order_by(Asset.created_at.desc())
        if status is not None:
            stmt = stmt.where(Asset.status == status)
        return list((await db.execute(stmt)).scalars())

    async def list_for_shot(self, db: AsyncSession, project_id: str, shot_id: str) -> list[Asset]:
        stmt = (
            select(Asset)
            .join(AssetShotLink, AssetShotLink.asset_db_id == Asset.id)
            .where(
                AssetShotLink.project_id == project_id,
                AssetShotLink.shot_id == shot_id,
                Asset.project_id == project_id,  # 双保险：防跨项目
            )
            .order_by(Asset.created_at.desc())
        )
        return list((await db.execute(stmt)).scalars())

    async def update_asset(
        self, db: AsyncSession, project_id: str, asset_db_id: str, data: AssetUpdate
    ) -> Asset:
        row = await self.get_asset(db, project_id, asset_db_id)
        if row.status == "generating":
            raise AssetLockedError(asset_db_id)
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(row, field, value)
        await db.flush()
        return row

    async def _link(self, db: AsyncSession, asset: Asset, shot_id: str) -> None:
        """幂等建 link：先查重；IntegrityError 为并发竞态兜底，rollback 幂等。"""
        _validate_id(shot_id)
        hit = await db.execute(
            select(AssetShotLink.id).where(
                AssetShotLink.asset_db_id == asset.id, AssetShotLink.shot_id == shot_id
            )
        )
        if hit.first() is not None:
            return
        db.add(AssetShotLink(project_id=asset.project_id, asset_db_id=asset.id, shot_id=shot_id))
        try:
            await db.flush()
        except IntegrityError:
            await db.rollback()

    async def link_shot(
        self, db: AsyncSession, project_id: str, asset_db_id: str, shot_id: str
    ) -> Asset:
        asset = await self.get_asset(db, project_id, asset_db_id)
        await self._link(db, asset, shot_id)
        return asset

    async def unlink_shot(
        self, db: AsyncSession, project_id: str, asset_db_id: str, shot_id: str
    ) -> None:
        asset = await self.get_asset(db, project_id, asset_db_id)
        result = await db.execute(
            delete(AssetShotLink).where(
                AssetShotLink.asset_db_id == asset.id,
                AssetShotLink.project_id == asset.project_id,
                AssetShotLink.shot_id == shot_id,
            )
        )
        if result.rowcount == 0:
            raise AssetNotFoundError(asset_db_id, message=f"link not found: shot {shot_id!r}")
        await db.flush()

    async def set_status(
        self,
        db: AsyncSession,
        project_id: str,
        asset_db_id: str,
        to_status: str,
        error_message: str | None = None,
    ) -> Asset:
        """通用转换入口：非法转移 -> InvalidAssetStateError；失败终态必须写
        error_message（failed 要求非空），否则 error_message 置 None。"""
        row = await self.get_asset(db, project_id, asset_db_id)
        try:
            lifecycle.validate_transition(row.status, to_status)
        except lifecycle.IllegalAssetTransition as exc:
            raise InvalidAssetStateError(exc) from exc
        if to_status == "failed" and not error_message:
            raise InvalidAssetStateError(
                "transition to 'failed' requires a non-empty error_message"
            )
        row.error_message = error_message if to_status in ("failed", "cancelled") else None
        row.status = to_status
        await db.flush()
        return row

    async def mark_generating(
        self, db: AsyncSession, project_id: str, asset_db_id: str
    ) -> Asset:
        """pending -> generating 便捷封装。"""
        return await self.set_status(db, project_id, asset_db_id, "generating")

    async def mark_ready(
        self,
        db: AsyncSession,
        project_id: str,
        asset_db_id: str,
        file: SavedFile,
        provider: str | None = None,
        model: str | None = None,
        generation_params: dict | None = None,
        seed: int | None = None,
    ) -> Asset:
        """generating -> ready：先验文件真实存在（缺失抛 StorageError 且不改
        状态，防止 DB 标 ready 而磁盘无文件），再写全文件元数据。"""
        row = await self.get_asset(db, project_id, asset_db_id)
        if not storage.file_exists(project_id, row.id, file.relative_path):
            raise StorageError(f"asset file missing on disk: {file.relative_path!r}")
        try:
            lifecycle.validate_transition(row.status, "ready")
        except lifecycle.IllegalAssetTransition as exc:
            raise InvalidAssetStateError(exc) from exc
        row.status = "ready"
        row.file_path = file.relative_path
        row.mime_type = file.mime_type
        row.file_size = file.size
        row.width = file.width
        row.height = file.height
        if provider is not None:
            row.provider = provider
        if model is not None:
            row.model = model
        if generation_params is not None:
            row.generation_params = generation_params
        if seed is not None:
            row.seed = seed
        row.error_message = None
        await db.flush()
        return row

    async def mark_failed(
        self, db: AsyncSession, project_id: str, asset_db_id: str, error_message: str
    ) -> Asset:
        if not error_message:
            raise InvalidAssetStateError("mark_failed requires a non-empty error_message")
        return await self.set_status(
            db, project_id, asset_db_id, "failed", error_message=error_message
        )

    async def prepare_retry(
        self, db: AsyncSession, project_id: str, asset_db_id: str
    ) -> Asset:
        """failed/cancelled -> pending（retry_count+1）；ready -> pending（显式
        重生成准备，retry_count 不动）；generating -> AssetLockedError。"""
        row = await self.get_asset(db, project_id, asset_db_id)
        if row.status == "generating":
            raise AssetLockedError(asset_db_id)
        was_ready = row.status == "ready"
        row = await self.set_status(db, project_id, asset_db_id, "pending")
        if not was_ready:
            row.retry_count += 1
        await db.flush()
        return row

    async def check_file(self, db: AsyncSession, project_id: str, asset_db_id: str) -> bool:
        row = await self.get_asset(db, project_id, asset_db_id)
        if not row.file_path:
            return False
        return storage.file_exists(project_id, asset_db_id, row.file_path)

    async def delete_asset(
        self, db: AsyncSession, project_id: str, asset_db_id: str
    ) -> None:
        """顺序：先删 links，再删磁盘目录，最后删行——文件删除失败
        （StorageError）时不删 DB 行，保证可重试、不留孤儿 ready 行。"""
        row = await self.get_asset(db, project_id, asset_db_id)
        if row.status == "generating":
            raise AssetLockedError(asset_db_id)
        await db.execute(delete(AssetShotLink).where(AssetShotLink.asset_db_id == row.id))
        storage.delete_dir(project_id, asset_db_id)
        await db.delete(row)
        await db.flush()

    async def sync_from_storyboard(self, db: AsyncSession, project_id: str) -> dict:
        """扫描最新分镜，按规则为 ai-image 素材规格幂等建/补 Asset 行并建 Shot 关联。

        规则（roadmap §5.1）：仅 generation_method == "ai-image" 的 AssetSpec 进入
        素材体系；undecided/stock/manual/none 跳过。不 commit（路由层提交）。
        返回 {"created": n, "updated": m, "assets": [Asset, ...]}。
        """
        from app.models import StoryboardVersion
        from app.schemas import Storyboard

        latest = await db.scalar(
            select(StoryboardVersion)
            .where(StoryboardVersion.project_id == project_id)
            .order_by(StoryboardVersion.version.desc())
            .limit(1)
        )
        if latest is None:
            return {"created": 0, "updated": 0, "assets": []}
        storyboard = Storyboard.model_validate(latest.storyboard_json)
        created = updated = 0
        touched: dict[str, Asset] = {}
        for scene in storyboard.scenes:
            for shot in scene.shots:
                for spec in shot.assets:
                    if spec.generation_method != "ai-image":
                        continue
                    row = await db.scalar(select(Asset).where(
                        Asset.project_id == project_id, Asset.asset_id == spec.asset_id))
                    if row is None:
                        row = Asset(
                            project_id=project_id, asset_id=spec.asset_id,
                            status="pending", asset_type=spec.type,
                            generation_method=spec.generation_method,
                            prompt=(spec.requirement or None),
                        )
                        db.add(row)
                        await db.flush()
                        created += 1
                    elif not row.prompt and spec.requirement:
                        row.prompt = spec.requirement
                        updated += 1
                    link = await db.scalar(select(AssetShotLink).where(
                        AssetShotLink.asset_db_id == row.id,
                        AssetShotLink.shot_id == shot.shot_id))
                    if link is None:
                        try:
                            _validate_id(shot.shot_id)
                        except PathSafetyError:
                            touched[row.id] = row
                            continue
                        db.add(AssetShotLink(
                            project_id=project_id, asset_db_id=row.id, shot_id=shot.shot_id))
                        await db.flush()
                        updated += 1
                    touched[row.id] = row
        return {"created": created, "updated": updated, "assets": list(touched.values())}

    async def upload_file(
        self, db: AsyncSession, project_id: str, asset_db_id: str,
        data: bytes, filename: str,
    ) -> Asset:
        """手动上传/替换素材：落盘并置 ready（manual 路径）。

        generating 锁死；扩展名只允许 png/jpg/jpeg/webp。
        """
        row = await self.get_asset(db, project_id, asset_db_id)
        if row.status == "generating":
            raise AssetLockedError(asset_db_id)
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ("png", "jpg", "jpeg", "webp"):
            raise PathSafetyError(f"unsupported upload extension: {filename!r}")
        try:
            lifecycle.validate_transition(row.status, "ready")
        except lifecycle.IllegalAssetTransition as exc:
            raise InvalidAssetStateError(exc) from exc
        saved = storage.save_file(project_id, asset_db_id, data, ext)
        row.status = "ready"
        row.file_path = saved.relative_path
        row.mime_type = saved.mime_type
        row.file_size = saved.size
        row.width = saved.width
        row.height = saved.height
        row.provider = "manual-upload"
        row.model = None
        row.generation_params = {"source": "manual-upload", "filename": filename}
        row.error_message = None
        await db.flush()
        return row


async def reconcile_stale_generating(db: AsyncSession) -> list[str]:
    """进程重启后对账遗留 generating 行，返回受影响 asset_db_id 列表。

    这就是「不允许把遗留任务无脑判 failed」的实现——以磁盘实际文件为准：
    save_file 的 .tmp -> os.replace 原子写保证「文件存在即完整」，故
    文件存在 -> 转 ready；文件缺失 -> 转 failed（error_message 见代码）。
    """
    result = await db.execute(select(Asset).where(Asset.status == "generating"))
    affected: list[str] = []
    for row in result.scalars():
        present = bool(row.file_path) and storage.file_exists(
            row.project_id, row.id, row.file_path
        )
        lifecycle.validate_transition(row.status, "ready" if present else "failed")
        row.status = "ready" if present else "failed"
        if not present:
            row.error_message = "进程重启中断，文件缺失"
        affected.append(row.id)
    if affected:
        await db.flush()
    return affected
